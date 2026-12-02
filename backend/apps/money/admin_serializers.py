
import logging

from rest_framework import serializers

from apps.core import crypto
from apps.core.serializers import StrictSerializer
from apps.kyc.admin_serializers import AdminAuditOutput
from apps.money.models import WithdrawalRequest

logger = logging.getLogger(__name__)


def extract_creator_upi(obj: WithdrawalRequest) -> str | None:
    """Resolve creator's UPI ID from payout_details, Creator.upi_id, or KycProfile."""
    details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
    vpa = details.get("upiId") or details.get("upi_id") or details.get("vpa")
    if vpa:
        return str(vpa).strip() or None
    creator = getattr(obj, "creator", None)
    if creator and getattr(creator, "upi_id", ""):
        return creator.upi_id.strip() or None
    user = getattr(creator, "user", None) if creator else None
    kyc = getattr(user, "kyc", None) if user else None
    if kyc:
        if getattr(kyc, "upi_id_ciphertext", ""):
            try:
                return crypto.decrypt(kyc.upi_id_ciphertext, context=f"kyc.upi:{kyc.user_id}").strip() or None
            except Exception as exc:  # noqa: BLE001
                logger.debug("Unable to decrypt KYC UPI for withdrawal %s: %s", obj.pk, exc)
        if getattr(kyc, "upi_id_masked", ""):
            return kyc.upi_id_masked
    return None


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
    reference = serializers.SerializerMethodField()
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
            "reference",
            "status",
            "rejectionReason",
            "createdAt",
            "processedAt",
        )

    def get_upiId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        return extract_creator_upi(obj)

    def get_reference(self, obj: WithdrawalRequest) -> str | None:
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("reference") or details.get("utr") or None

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
    utr = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminPayoutMarkSentResult(serializers.Serializer):
    payout = AdminPayoutOutput()
    audit = AdminAuditOutput()
