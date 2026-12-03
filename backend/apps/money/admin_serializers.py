
from rest_framework import serializers

from apps.core.serializers import StrictSerializer, normalize_utr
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
    amountPaise = serializers.IntegerField(source="amount_paise")  # noqa: N815
    rejectionReason = serializers.CharField(source="rejection_reason", allow_blank=True)  # noqa: N815
    payoutMethod = serializers.SerializerMethodField()  # noqa: N815
    upiId = serializers.SerializerMethodField()  # noqa: N815
    utr = serializers.SerializerMethodField()
    reference = serializers.SerializerMethodField()
    orderId = serializers.SerializerMethodField()  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815
    processedAt = serializers.DateTimeField(source="processed_at", allow_null=True)  # noqa: N815

    class Meta:
        model = WithdrawalRequest
        fields = (
            "id",
            "creatorId",
            "creatorName",
            "creatorHandle",
            "amountPaise",
            "currency",
            "payoutMethod",
            "upiId",
            "utr",
            "reference",
            "orderId",
            "status",
            "rejectionReason",
            "createdAt",
            "processedAt",
        )

    def get_upiId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        return extract_creator_upi(obj)

    def get_utr(self, obj: WithdrawalRequest) -> str | None:
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("utr") or details.get("reference") or None

    def get_reference(self, obj: WithdrawalRequest) -> str | None:
        return self.get_utr(obj)

    def get_orderId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("orderId") or None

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


class AdminPayoutMarkSentInput(StrictSerializer):
    reference = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")
    utr = serializers.CharField(required=False, allow_blank=True, max_length=64, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")

    def validate_utr(self, value: str) -> str:
        if not value or not value.strip():
            return ""
        return normalize_utr(value)


class AdminPayoutMarkSentResult(serializers.Serializer):
    payout = AdminPayoutOutput()
    audit = AdminAuditOutput()
