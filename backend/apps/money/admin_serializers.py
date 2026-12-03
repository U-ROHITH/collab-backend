
from typing import Any
from uuid import UUID

from rest_framework import serializers

from apps.core.serializers import StrictSerializer, normalize_utr
from apps.creators.serializers import money
from apps.kyc.admin_serializers import AdminAuditOutput
from apps.money.models import WithdrawalRequest
from apps.money.serializers import extract_creator_upi


class AdminPlatformRulesOutput(serializers.Serializer):
    commissionPct = serializers.FloatField()  # noqa: N815
    gatewayPct = serializers.FloatField()  # noqa: N815


class AdminFinanceMonthlyBreakdown(serializers.Serializer):
    month = serializers.CharField()
    gmvPaise = serializers.IntegerField()  # noqa: N815
    revenuePaise = serializers.IntegerField()  # noqa: N815
    gstPaise = serializers.IntegerField()  # noqa: N815
    tdsPaise = serializers.IntegerField()  # noqa: N815
    payoutsPaise = serializers.IntegerField()  # noqa: N815
    ordersCount = serializers.IntegerField()  # noqa: N815


class AdminFinanceSummaryOutput(serializers.Serializer):
    totalGmvPaise = serializers.IntegerField()  # noqa: N815
    totalRevenuePaise = serializers.IntegerField()  # noqa: N815
    totalGstPaise = serializers.IntegerField()  # noqa: N815
    totalTdsPaise = serializers.IntegerField()  # noqa: N815
    escrowHeldPaise = serializers.IntegerField()  # noqa: N815
    payoutsProcessedPaise = serializers.IntegerField()  # noqa: N815
    months = serializers.IntegerField()
    monthly = AdminFinanceMonthlyBreakdown(many=True)


class AdminPayoutOutput(serializers.ModelSerializer):
    creatorId = serializers.UUIDField(source="creator_id")  # noqa: N815
    creatorName = serializers.CharField(source="creator.display_name")  # noqa: N815
    creatorHandle = serializers.CharField(source="creator.slug")  # noqa: N815
    creator = serializers.SerializerMethodField()
    amount = serializers.SerializerMethodField()
    amountPaise = serializers.IntegerField(source="amount_paise")  # noqa: N815
    rejectionReason = serializers.CharField(source="rejection_reason", allow_blank=True)  # noqa: N815
    payoutMethod = serializers.SerializerMethodField()  # noqa: N815
    upiId = serializers.SerializerMethodField()  # noqa: N815
    mobile = serializers.SerializerMethodField()
    utr = serializers.SerializerMethodField()
    reference = serializers.SerializerMethodField()
    orderId = serializers.SerializerMethodField()  # noqa: N815
    order = serializers.SerializerMethodField()
    brand = serializers.SerializerMethodField()
    brandConfirmed = serializers.BooleanField(source="brand_confirmed")  # noqa: N815
    brandConfirmedAt = serializers.DateTimeField(source="brand_confirmed_at", allow_null=True)  # noqa: N815
    brandConfirmedNote = serializers.CharField(source="brand_confirmed_note", allow_blank=True)  # noqa: N815
    sentAt = serializers.DateTimeField(source="processed_at", allow_null=True)  # noqa: N815
    note = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815
    processedAt = serializers.DateTimeField(source="processed_at", allow_null=True)  # noqa: N815

    class Meta:
        model = WithdrawalRequest
        fields = (
            "id",
            "creatorId",
            "creatorName",
            "creatorHandle",
            "creator",
            "amount",
            "amountPaise",
            "currency",
            "payoutMethod",
            "upiId",
            "mobile",
            "utr",
            "reference",
            "orderId",
            "order",
            "brand",
            "status",
            "brandConfirmed",
            "brandConfirmedAt",
            "brandConfirmedNote",
            "sentAt",
            "note",
            "rejectionReason",
            "createdAt",
            "processedAt",
        )

    def _resolve_order(self, obj: WithdrawalRequest) -> Any:
        if obj.order_id and obj.order:
            return obj.order
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        oid = details.get("orderId")
        if not oid:
            return None
        from apps.orders.models import Order

        try:
            return Order.objects.select_related("brand", "brand__owner").filter(pk=UUID(str(oid))).first()
        except (ValueError, TypeError):
            return None

    def get_creator(self, obj: WithdrawalRequest) -> dict[str, Any]:
        c = obj.creator
        u = getattr(c, "user", None) if c else None
        return {
            "id": str(obj.creator_id),
            "name": c.display_name if c else "",
            "handle": c.slug if c else "",
            "upiId": extract_creator_upi(obj),
            "mobile": (getattr(u, "phone", None) or None) if u else None,
        }

    def get_amount(self, obj: WithdrawalRequest) -> dict[str, Any] | None:
        return money(obj.amount_paise)

    def get_upiId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        return extract_creator_upi(obj)

    def get_mobile(self, obj: WithdrawalRequest) -> str | None:
        u = getattr(obj.creator, "user", None) if obj.creator else None
        return (getattr(u, "phone", None) or None) if u else None

    def get_utr(self, obj: WithdrawalRequest) -> str | None:
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("utr") or details.get("reference") or None

    def get_reference(self, obj: WithdrawalRequest) -> str | None:
        return self.get_utr(obj)

    def get_note(self, obj: WithdrawalRequest) -> str | None:
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("note") or None

    def get_orderId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        if obj.order_id:
            return str(obj.order_id)
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("orderId") or None

    def get_order(self, obj: WithdrawalRequest) -> dict[str, Any] | None:
        order = self._resolve_order(obj)
        if not order:
            return None
        return {
            "id": str(order.id),
            "title": order.title,
            "status": order.status,
            "paymentStatus": order.payment_status,
            "price": money(order.subtotal_paise),
        }

    def get_brand(self, obj: WithdrawalRequest) -> dict[str, Any] | None:
        order = self._resolve_order(obj)
        brand = getattr(order, "brand", None) if order else None
        if not brand:
            return None
        owner = getattr(brand, "owner", None)
        return {
            "id": str(brand.id),
            "name": brand.name,
            "email": owner.email if owner else "",
            "mobile": (getattr(owner, "phone", None) or None) if owner else None,
        }

    def get_payoutMethod(self, obj: WithdrawalRequest) -> str:  # noqa: N802
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        method = obj.payout_method or "bank_transfer"
        if method == "upi":
            vpa = extract_creator_upi(obj) or ""
            if "@" in vpa:
                _handle, domain = vpa.split("@", 1)
                return f"upi: ***@{domain}"
            return "upi: ***"
        account = details.get("accountNumber") or details.get("account_number") or ""
        if account and len(account) >= 4:
            return f"bank: ***{account[-4:]}"
        return "bank: ***"


class AdminPayoutBrandConfirmedInput(StrictSerializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminPayoutMarkSentInput(StrictSerializer):
    reference = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")
    utr = serializers.CharField(required=False, allow_blank=True, max_length=64, default="")
    sentAt = serializers.DateTimeField(required=False, allow_null=True)  # noqa: N815
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")

    def validate_utr(self, value: str) -> str:
        if not value or not value.strip():
            return ""
        return normalize_utr(value)


class AdminPayoutMarkSentResult(serializers.Serializer):
    payout = AdminPayoutOutput()
    audit = AdminAuditOutput()
