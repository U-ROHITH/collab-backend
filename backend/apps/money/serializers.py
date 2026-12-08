import logging
from typing import Any

from rest_framework import serializers

from apps.core import crypto
from apps.core.serializers import MoneyField, StrictSerializer, UsageRightsSerializer
from apps.creators.serializers import money
from apps.money.models import PaymentReceipt, WalletTransaction, WithdrawalRequest

logger = logging.getLogger(__name__)


def extract_creator_upi_from_creator(creator: Any) -> str | None:
    """Resolve creator's UPI ID from Creator.upi_id or KycProfile."""
    if not creator:
        return None
    if getattr(creator, "upi_id", ""):
        return creator.upi_id.strip() or None
    user = getattr(creator, "user", None)
    kyc = getattr(user, "kyc", None) if user else None
    if kyc:
        if getattr(kyc, "upi_id_ciphertext", ""):
            try:
                return crypto.decrypt(kyc.upi_id_ciphertext, context=f"kyc.upi:{kyc.user_id}").strip() or None
            except Exception as exc:  # noqa: BLE001
                logger.debug("Unable to decrypt KYC UPI for creator %s: %s", getattr(creator, "pk", None), exc)
        if getattr(kyc, "upi_id_masked", ""):
            return kyc.upi_id_masked
    return None


def extract_creator_upi(obj: WithdrawalRequest) -> str | None:
    """Resolve creator's UPI ID from payout_details, Creator.upi_id, or KycProfile."""
    details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
    vpa = details.get("upiId") or details.get("upi_id") or details.get("vpa")
    if vpa:
        return str(vpa).strip() or None
    return extract_creator_upi_from_creator(getattr(obj, "creator", None))


class PaymentCheckoutInput(StrictSerializer):
    orderId = serializers.UUIDField(required=False)  # noqa: N815
    packageId = serializers.UUIDField(required=False)  # noqa: N815
    # Accepted for older clients; the cart is checked out whenever neither orderId nor packageId is given.
    cart = serializers.BooleanField(required=False, default=False)
    currency = serializers.ChoiceField(choices=["INR"], required=False, default="INR")  # order amounts are INR paise
    usageRights = UsageRightsSerializer(required=False)  # noqa: N815  required for packageId / cart

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.get("orderId") and "usageRights" not in attrs:
            # A new order's terms are the brand's choice: never filled in for them.
            raise serializers.ValidationError({"usageRights": ["Choose usage rights for this purchase."]})
        return attrs


class CheckoutSessionOutput(serializers.Serializer):
    sessionId = serializers.UUIDField()  # noqa: N815
    gateway = serializers.CharField()
    orderId = serializers.CharField()  # noqa: N815
    razorpayOrderId = serializers.CharField(required=False)  # noqa: N815
    amount = serializers.DictField()
    amountPaise = serializers.IntegerField()  # noqa: N815
    currency = serializers.CharField()
    key = serializers.CharField()
    keyId = serializers.CharField(required=False)  # noqa: N815
    brand = serializers.DictField()
    orders = serializers.ListField(child=serializers.CharField())


class PaymentVerifyInput(StrictSerializer):
    orderId = serializers.CharField(required=False)  # noqa: N815
    paymentId = serializers.CharField(required=False)  # noqa: N815
    signature = serializers.CharField(required=False, allow_blank=True)
    razorpayOrderId = serializers.CharField(required=False)  # noqa: N815
    razorpayPaymentId = serializers.CharField(required=False)  # noqa: N815
    razorpaySignature = serializers.CharField(required=False, allow_blank=True)  # noqa: N815
    event = serializers.CharField(required=False)
    payload = serializers.JSONField(required=False)


class PaymentReceiptOutput(serializers.ModelSerializer):
    receiptId = serializers.UUIDField(source="id")  # noqa: N815
    receiptNumber = serializers.CharField(source="receipt_number")  # noqa: N815
    orderId = serializers.UUIDField(source="order_id")  # noqa: N815
    amount = serializers.SerializerMethodField()
    paymentId = serializers.CharField(source="gateway_payment_id")  # noqa: N815
    paidAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = PaymentReceipt
        fields = (
            "receiptId",
            "receiptNumber",
            "orderId",
            "amount",
            "status",
            "paymentId",
            "paidAt",
        )

    def get_amount(self, obj: PaymentReceipt) -> dict[str, Any] | None:
        return money(obj.amount_paise)


class WalletTransactionOutput(serializers.ModelSerializer):
    amount = serializers.SerializerMethodField()
    balanceAfter = serializers.SerializerMethodField()  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = WalletTransaction
        fields = ("id", "type", "amount", "balanceAfter", "description", "createdAt")

    def get_amount(self, obj: WalletTransaction) -> dict[str, Any] | None:
        return money(obj.amount_paise)

    def get_balanceAfter(self, obj: WalletTransaction) -> dict[str, Any] | None:  # noqa: N802
        return money(obj.balance_after_paise)


class CreatorWalletOutput(serializers.Serializer):
    balance = serializers.SerializerMethodField()
    availableBalance = serializers.SerializerMethodField()  # noqa: N815
    pendingBalance = serializers.SerializerMethodField()  # noqa: N815
    totalEarned = serializers.SerializerMethodField()  # noqa: N815
    totalWithdrawn = serializers.SerializerMethodField()  # noqa: N815
    transactions = WalletTransactionOutput(many=True)

    def get_balance(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        return money(obj["wallet"].balance_paise)

    def get_availableBalance(self, obj: dict[str, Any]) -> dict[str, Any] | None:  # noqa: N802
        return money(obj["wallet"].balance_paise)

    def get_pendingBalance(self, obj: dict[str, Any]) -> dict[str, Any] | None:  # noqa: N802
        return money(obj["pending_paise"])

    def get_totalEarned(self, obj: dict[str, Any]) -> dict[str, Any] | None:  # noqa: N802
        return money(obj["wallet"].total_earned_paise)

    def get_totalWithdrawn(self, obj: dict[str, Any]) -> dict[str, Any] | None:  # noqa: N802
        return money(obj["wallet"].total_withdrawn_paise)


class CreatorPayoutSummaryOutput(CreatorWalletOutput):
    upiId = serializers.SerializerMethodField()  # noqa: N815
    payouts = serializers.SerializerMethodField()

    def get_upiId(self, obj: dict[str, Any]) -> str | None:  # noqa: N802
        creator = obj.get("creator") or getattr(obj["wallet"], "creator", None)
        return extract_creator_upi_from_creator(creator)

    def get_payouts(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        payouts = obj.get("payouts") or []
        return WithdrawalOutput(payouts, many=True).data


class WithdrawalInput(StrictSerializer):
    amount = MoneyField(required=False)
    amountPaise = serializers.IntegerField(min_value=1, required=False)  # noqa: N815
    payoutMethod = serializers.ChoiceField(choices=["upi", "bank_transfer"])  # noqa: N815
    payoutDetails = serializers.DictField(child=serializers.CharField(max_length=120))  # noqa: N815


class WithdrawalOutput(serializers.ModelSerializer):
    amount = serializers.SerializerMethodField()
    payoutMethod = serializers.CharField(source="payout_method")  # noqa: N815
    payoutDetails = serializers.JSONField(source="payout_details")  # noqa: N815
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
            "amount",
            "payoutMethod",
            "payoutDetails",
            "upiId",
            "utr",
            "reference",
            "orderId",
            "status",
            "createdAt",
            "processedAt",
        )

    def get_amount(self, obj: WithdrawalRequest) -> dict[str, Any] | None:
        return money(obj.amount_paise)

    def get_upiId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        return extract_creator_upi(obj)

    def get_utr(self, obj: WithdrawalRequest) -> str | None:
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("utr") or details.get("reference") or None

    def get_reference(self, obj: WithdrawalRequest) -> str | None:
        return self.get_utr(obj)

    def get_orderId(self, obj: WithdrawalRequest) -> str | None:  # noqa: N802
        if getattr(obj, "order_id", None):
            return str(obj.order_id)
        details = obj.payout_details if isinstance(obj.payout_details, dict) else {}
        return details.get("orderId") or None
