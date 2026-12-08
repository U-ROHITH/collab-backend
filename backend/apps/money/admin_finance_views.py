import csv
import io
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import record_audit
from apps.core.exceptions import Conflict, NotFound
from apps.core.serializers import format_inr_amount
from apps.identity.models import AdminRole
from apps.identity.permissions import RequireAdminRoles
from apps.money.admin_serializers import (
    AdminFinanceSummaryOutput,
    AdminPayoutBrandConfirmedInput,
    AdminPayoutMarkSentInput,
    AdminPayoutMarkSentResult,
    AdminPayoutOutput,
    AdminPlatformRulesOutput,
    extract_creator_upi,
)
from apps.money.models import PlatformRule, WithdrawalRequest
from apps.notifications.services import notify
from apps.orders.admin_views import ESCROW_HELD_STATUSES
from apps.orders.models import Order, OrderStatus
from apps.orders.services import system_event

PAID_PAYOUT_STATUSES = ("paid", "released", "completed")


@extend_schema(tags=["Admin - Finance"])
class AdminPlatformRulesView(APIView):
    """Get platform commission and gateway fee percentages."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN, AdminRole.TRUST_SAFETY)]

    @extend_schema(responses={200: AdminPlatformRulesOutput})
    def get(self, request: Request) -> Response:
        rule = PlatformRule.objects.filter(key="default").first()
        if rule is None:
            return Response({"commissionPct": 10.0, "gatewayPct": 2.0})
        return Response(
            {
                "commissionPct": float(rule.commission_pct),
                "gatewayPct": float(rule.gateway_pct),
            }
        )


def _month_bounds(now: datetime, count: int) -> list[tuple[datetime, datetime]]:
    """[start, end) of this month and the count-1 before it, newest first."""
    bounds = []
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _ in range(count):
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
        bounds.append((start, end))
        if start.month == 1:
            start = start.replace(year=start.year - 1, month=12)
        else:
            start = start.replace(month=start.month - 1)
    return bounds


@extend_schema(tags=["Admin - Finance"])
class AdminFinanceSummaryView(APIView):
    """Financial summary with GMV, platform revenue, escrow held, and monthly breakdown."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN)]

    @extend_schema(
        parameters=[
            OpenApiParameter("months", int, description="Number of months (3 or 6, default: 3)", required=False),
        ],
        responses={200: AdminFinanceSummaryOutput},
    )
    def get(self, request: Request) -> Response:
        try:
            months_count = int(request.query_params.get("months", 3))
            if months_count not in (3, 6):
                months_count = 3
        except (ValueError, TypeError):
            months_count = 3

        now = timezone.now()
        start_date = now - timedelta(days=months_count * 30)

        # Every figure comes from three grouped queries (one round trip each), not one query per month.
        bounds = _month_bounds(now, months_count)
        money_fields = {"gmv": "subtotal_paise", "rev": "platform_fee_paise", "gst": "gst_paise", "tds": "tds_paise"}
        completed_in = Q(status=OrderStatus.COMPLETED)
        order_aggs: dict[str, Any] = {
            f"total_{key}": Sum(field, filter=completed_in & Q(completed_at__gte=start_date))
            for key, field in money_fields.items()
        }
        order_aggs["escrow"] = Sum("subtotal_paise", filter=Q(status__in=ESCROW_HELD_STATUSES))
        for i, (m_start, m_end) in enumerate(bounds):
            in_month = completed_in & Q(completed_at__gte=m_start, completed_at__lt=m_end)
            order_aggs[f"m{i}_count"] = Count("id", filter=in_month)
            for key, field in money_fields.items():
                order_aggs[f"m{i}_{key}"] = Sum(field, filter=in_month)
        o = Order.objects.aggregate(**order_aggs)

        paid = Q(status__in=PAID_PAYOUT_STATUSES)
        payout_aggs: dict[str, Any] = {"total": Sum("amount_paise", filter=paid & Q(processed_at__gte=start_date))}
        for i, (m_start, m_end) in enumerate(bounds):
            in_month = Q(processed_at__gte=m_start, processed_at__lt=m_end)
            payout_aggs[f"m{i}"] = Sum("amount_paise", filter=paid & in_month)
        w = WithdrawalRequest.objects.aggregate(**payout_aggs)

        total_gmv, total_revenue = o["total_gmv"] or 0, o["total_rev"] or 0
        total_gst, total_tds = o["total_gst"] or 0, o["total_tds"] or 0
        escrow_held = o["escrow"] or 0
        payouts_processed = w["total"] or 0
        monthly = [
            {
                "month": m_start.strftime("%Y-%m"),
                "gmvPaise": o[f"m{i}_gmv"] or 0,
                "revenuePaise": o[f"m{i}_rev"] or 0,
                "gstPaise": o[f"m{i}_gst"] or 0,
                "tdsPaise": o[f"m{i}_tds"] or 0,
                "payoutsPaise": w[f"m{i}"] or 0,
                "ordersCount": o[f"m{i}_count"],
            }
            for i, (m_start, _) in enumerate(bounds)
        ]

        return Response(
            {
                "totalGmvPaise": total_gmv,
                "totalRevenuePaise": total_revenue,
                "totalGstPaise": total_gst,
                "totalTdsPaise": total_tds,
                "escrowHeldPaise": escrow_held,
                "payoutsProcessedPaise": payouts_processed,
                "months": months_count,
                "monthly": monthly,
            }
        )


STATUS_MAP = {
    "paid": "paid",
    "released": "released",
    "completed": "completed",
    "scheduled": "pending",
    "pending": "pending",
    "processing": "processing",
    "cancelled": "rejected",
    "rejected": "rejected",
}


def _apply_status_filter(qs, st: str | None):  # type: ignore[no-untyped-def]
    if not st:
        return qs
    lowered = st.lower()
    if lowered in ("paid", "released", "completed"):
        return qs.filter(status__in=PAID_PAYOUT_STATUSES)
    return qs.filter(status=STATUS_MAP.get(lowered, st))


@extend_schema(tags=["Admin - Finance"])
class AdminPayoutListView(APIView):
    """List withdrawal requests and payouts with filters."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN)]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "status", str, description="paid, released, scheduled, processing, cancelled", required=False
            ),
            OpenApiParameter("creatorId", str, description="Filter by creator UUID", required=False),
            OpenApiParameter("limit", int, description="Page limit (default: 20, max: 100)", required=False),
            OpenApiParameter("cursor", str, description="Pagination cursor ID", required=False),
        ],
        responses={200: AdminPayoutOutput(many=True)},
    )
    def get(self, request: Request) -> Response:
        qs = WithdrawalRequest.objects.select_related(
            "creator", "creator__user", "creator__user__kyc", "order", "order__brand", "order__brand__owner"
        ).all()
        qs = _apply_status_filter(qs, request.query_params.get("status"))

        c_id = request.query_params.get("creatorId")
        if c_id:
            try:
                qs = qs.filter(creator_id=UUID(c_id))
            except (ValueError, TypeError):
                qs = qs.none()

        try:
            limit = min(max(int(request.query_params.get("limit", 20)), 1), 100)
        except (ValueError, TypeError):
            limit = 20

        payouts = list(qs.order_by("-created_at")[:limit])
        return Response(AdminPayoutOutput(payouts, many=True).data)


@extend_schema(tags=["Admin - Finance"])
class AdminPayoutExportView(APIView):
    """Export payouts to CSV with masked payout methods; logs audit."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN)]

    @extend_schema(responses={200: None})
    def get(self, request: Request) -> HttpResponse:
        qs = WithdrawalRequest.objects.select_related("creator", "creator__user", "creator__user__kyc").all()
        qs = _apply_status_filter(qs, request.query_params.get("status"))

        payouts = list(qs.order_by("-created_at"))

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Payout ID",
                "Creator ID",
                "Creator Name",
                "Creator Handle",
                "Amount (INR)",
                "Status",
                "Payout Method",
                "UPI ID",
                "Created At",
                "Processed At",
            ]
        )

        for p in payouts:
            details = p.payout_details or {}
            method = p.payout_method or "bank_transfer"
            creator_upi = extract_creator_upi(p) or ""
            if method == "upi":
                vpa = creator_upi
                masked_method = f"upi: ***@{vpa.split('@')[1]}" if "@" in vpa else "upi: ***"
            else:
                acc = details.get("accountNumber") or details.get("account_number") or ""
                masked_method = f"bank: ***{acc[-4:]}" if len(acc) >= 4 else "bank: ***"

            writer.writerow(
                [
                    str(p.id),
                    str(p.creator_id),
                    p.creator.display_name if p.creator else "",
                    p.creator.slug if p.creator else "",
                    f"{p.amount_paise / 100.0:.2f}",
                    p.status,
                    masked_method,
                    creator_upi,
                    p.created_at.isoformat() if p.created_at else "",
                    p.processed_at.isoformat() if p.processed_at else "",
                ]
            )

        record_audit(
            admin=request.user,
            action="payouts.export",
            target="finance:payouts",
            detail={"count": len(payouts), "filters": dict(request.query_params)},
        )

        response = HttpResponse(output.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="payouts.csv"'
        return response


@extend_schema(tags=["Admin - Finance"])
class AdminPayoutBrandConfirmedView(APIView):
    """Record that the admin team confirmed satisfaction with the brand before paying creator."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN)]

    @extend_schema(request=AdminPayoutBrandConfirmedInput, responses={200: AdminPayoutMarkSentResult})
    def post(self, request: Request, id: UUID) -> Response:
        inp = AdminPayoutBrandConfirmedInput(data=request.data or {})
        inp.is_valid(raise_exception=True)
        note = (inp.validated_data.get("note") or "").strip()

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects.select_for_update(of=("self",))
                .select_related(
                    "creator", "creator__user", "creator__user__kyc", "order", "order__brand", "order__brand__owner"
                )
                .filter(pk=id)
                .first()
            )
            if withdrawal is None:
                raise NotFound("Payout not found.")
            if withdrawal.status == "rejected":
                raise Conflict("Rejected payout cannot be confirmed.", code="INVALID_STATUS")

            now = timezone.now()
            details = dict(withdrawal.payout_details or {})
            details["brandConfirmedBy"] = str(request.user.id)
            details["brandConfirmedAt"] = now.isoformat()
            if note:
                details["brandConfirmedNote"] = note

            withdrawal.brand_confirmed = True
            withdrawal.brand_confirmed_at = now
            withdrawal.brand_confirmed_note = note
            withdrawal.payout_details = details
            withdrawal.save(
                update_fields=[
                    "brand_confirmed",
                    "brand_confirmed_at",
                    "brand_confirmed_note",
                    "payout_details",
                    "updated_at",
                ]
            )

            audit = record_audit(
                admin=request.user,
                action="payout.brand_confirmed",
                target=withdrawal,
                detail={
                    "creatorId": str(withdrawal.creator_id),
                    "amountPaise": withdrawal.amount_paise,
                    **({"note": note} if note else {}),
                },
            )
            return Response({"payout": AdminPayoutOutput(withdrawal).data, "audit": audit})


@extend_schema(tags=["Admin - Finance"])
class AdminPayoutMarkSentView(APIView):
    """Mark a pending or processing withdrawal/payout as paid/sent and release the linked order."""

    permission_classes = [RequireAdminRoles(AdminRole.FINANCE, AdminRole.SUPER_ADMIN)]

    @extend_schema(request=AdminPayoutMarkSentInput, responses={200: AdminPayoutMarkSentResult})
    def post(self, request: Request, id: UUID) -> Response:
        inp = AdminPayoutMarkSentInput(data=request.data or {})
        inp.is_valid(raise_exception=True)
        v = inp.validated_data
        raw_data = request.data if isinstance(request.data, dict) else {}
        if "utr" in raw_data and not (v.get("utr") or "").strip():
            raise ValidationError({"utr": ["UTR cannot be blank."]})
        reference = (v.get("utr") or v.get("reference") or "").strip()
        sent_at_input = v.get("sentAt")
        note = (v.get("note") or "").strip()

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects.select_for_update(of=("self",))
                .select_related(
                    "creator", "creator__user", "creator__user__kyc", "order", "order__brand", "order__brand__owner"
                )
                .filter(pk=id)
                .first()
            )
            if withdrawal is None:
                raise NotFound("Payout not found.")
            if withdrawal.status in PAID_PAYOUT_STATUSES:
                raise Conflict("Payout has already been marked as sent.", code="ALREADY_COMPLETED")
            if withdrawal.status == "rejected":
                raise Conflict("Rejected payout cannot be marked as sent.", code="INVALID_STATUS")

            sent_at = sent_at_input or timezone.now()
            details = dict(withdrawal.payout_details or {})
            details["markedSentBy"] = str(request.user.id)
            details["sentAt"] = sent_at.isoformat()
            if reference:
                details["utr"] = reference
                details["reference"] = reference
            if note:
                details["note"] = note

            withdrawal.status = "paid"
            withdrawal.processed_at = sent_at
            withdrawal.payout_details = details
            withdrawal.save(update_fields=["status", "processed_at", "payout_details", "updated_at"])

            linked_order = withdrawal.order
            order_id_raw = details.get("orderId")
            if linked_order is None and order_id_raw:
                try:
                    linked_order = Order.objects.filter(pk=UUID(str(order_id_raw))).first()
                except (ValueError, TypeError):
                    linked_order = None
            if linked_order and linked_order.status == OrderStatus.APPROVED:
                reason = f"Payout sent ({reference})" if reference else "Payout sent by admin"
                linked_order = system_event(order_id=linked_order.id, event="complete", reason=reason)
                if sent_at_input is not None:
                    linked_order.released_at = sent_at_input
                    linked_order.completed_at = sent_at_input
                    linked_order.save(update_fields=["released_at", "completed_at", "updated_at"])

            audit = record_audit(
                admin=request.user,
                action="payout.mark_sent",
                target=withdrawal,
                detail={
                    "creatorId": str(withdrawal.creator_id),
                    "amountPaise": withdrawal.amount_paise,
                    "sentAt": sent_at.isoformat(),
                    **({"orderId": str(linked_order.id)} if linked_order else {}),
                    **({"utr": reference, "reference": reference} if reference else {}),
                    **({"note": note} if note else {}),
                },
            )

            rupees_str = format_inr_amount(withdrawal.amount_paise)
            if withdrawal.creator and withdrawal.creator.user_id:
                notify(
                    user_id=withdrawal.creator.user_id,
                    type="payout_sent",
                    title=f"₹{rupees_str} sent to your UPI ID",
                    body=f"Your payout of ₹{rupees_str} has been sent.",
                    data={
                        "withdrawalId": str(withdrawal.id),
                        "amountPaise": withdrawal.amount_paise,
                        "sentAt": sent_at.isoformat(),
                        **({"utr": reference, "reference": reference} if reference else {}),
                    },
                )

            return Response(
                {
                    "payout": AdminPayoutOutput(withdrawal).data,
                    "audit": audit,
                }
            )
