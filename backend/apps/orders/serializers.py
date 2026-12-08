from typing import Any

from rest_framework import serializers

from apps.core.dates import LocalDateField
from apps.core.parties import brand_public, creator_public
from apps.core.serializers import (
    HttpsURLField,
    MoneyField,
    StrictSerializer,
    normalize_12_digit_utr,
)
from apps.creators.serializers import money
from apps.orders import state_machine
from apps.orders.models import Deliverable, Dispute, Order, OrderStatus, PaymentStatus, Review
from apps.support.serializers import SupportTicketDetailOutput

ORDER_STATUS_LABELS: dict[str, str] = {
    OrderStatus.AWAITING_PAYMENT: "Awaiting payment",
    OrderStatus.FUNDED: "In escrow",
    OrderStatus.DRAFT_SUBMITTED: "Draft submitted",
    OrderStatus.REVISION_REQUESTED: "Revision requested",
    OrderStatus.APPROVED: "approved, payout pending",
    OrderStatus.COMPLETED: "Completed",
    OrderStatus.CANCELLED: "Cancelled",
    OrderStatus.REFUND_PENDING: "Refund pending",
    OrderStatus.REFUNDED: "Refunded",
    OrderStatus.DISPUTED: "Disputed",
}


def get_order_status_label(status_value: str) -> str:
    """Human-readable label for an OrderStatus, preserving 'approved, payout pending'."""
    return ORDER_STATUS_LABELS.get(status_value, status_value)


class OrderOutput(serializers.ModelSerializer):
    statusLabel = serializers.SerializerMethodField()  # noqa: N815
    paymentStatus = serializers.CharField(source="payment_status")  # noqa: N815
    price = serializers.SerializerMethodField()
    brand = serializers.SerializerMethodField()
    creator = serializers.SerializerMethodField()
    amounts = serializers.SerializerMethodField()
    paymentClaim = serializers.SerializerMethodField()  # noqa: N815
    refund = serializers.SerializerMethodField()
    usageRights = serializers.JSONField(source="usage_rights")  # noqa: N815
    sourceType = serializers.CharField(source="source_type")  # noqa: N815
    deliveryDays = serializers.IntegerField(source="delivery_days")  # noqa: N815
    revisionCount = serializers.IntegerField(source="revision_count")  # noqa: N815
    maxRevisions = serializers.IntegerField(source="max_revisions")  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815
    fundedAt = serializers.DateTimeField(source="funded_at")  # noqa: N815
    approvedAt = serializers.DateTimeField(source="approved_at")  # noqa: N815
    completedAt = serializers.DateTimeField(source="completed_at")  # noqa: N815
    releasedAt = serializers.DateTimeField(source="released_at")  # noqa: N815
    refundedAt = serializers.DateTimeField(source="refunded_at")  # noqa: N815
    allowedActions = serializers.SerializerMethodField()  # noqa: N815
    cancelReason = serializers.SerializerMethodField()  # noqa: N815
    review = serializers.SerializerMethodField()
    deadline = LocalDateField()  # "YYYY-MM-DD" (IST); null until funded for bid/package orders

    class Meta:
        model = Order
        fields = (
            "id",
            "status",
            "statusLabel",
            "paymentStatus",
            "version",
            "title",
            "deliverables",
            "brief",
            "brand",
            "creator",
            "price",
            "amounts",
            "paymentClaim",
            "refund",
            "usageRights",
            "sourceType",
            "deliveryDays",
            "deadline",
            "revisionCount",
            "maxRevisions",
            "createdAt",
            "fundedAt",
            "approvedAt",
            "completedAt",
            "releasedAt",
            "refundedAt",
            "allowedActions",
            "cancelReason",
            "review",
        )

    def get_statusLabel(self, obj: Order) -> str:  # noqa: N802
        return get_order_status_label(obj.status)

    def get_price(self, obj: Order) -> dict[str, Any]:
        return money(obj.subtotal_paise)  # type: ignore[return-value]

    def get_paymentClaim(self, obj: Order) -> dict[str, Any] | None:  # noqa: N802
        if not obj.payment_utr and obj.payment_claimed_amount_paise is None and not obj.payment_claim_rejected_reason:
            return None
        return {
            "utr": obj.payment_utr or None,
            "amount": money(obj.payment_claimed_amount_paise) if obj.payment_claimed_amount_paise is not None else None,
            "claimedAt": obj.payment_claimed_at,
            "rejectedReason": obj.payment_claim_rejected_reason or None,
        }

    def get_refund(self, obj: Order) -> dict[str, Any] | None:
        if obj.payment_status != PaymentStatus.REFUNDED and not obj.refunded_at:
            return None
        amt = obj.refund_amount_paise if obj.refund_amount_paise is not None else obj.brand_total_paise
        return {
            "utr": obj.refund_utr or None,
            "amount": money(amt),
            "note": obj.refund_note or None,
            "refundedAt": obj.refunded_at,
        }

    def get_brand(self, obj: Order) -> dict[str, Any]:
        return brand_public(obj.brand)

    def get_creator(self, obj: Order) -> dict[str, Any]:
        return creator_public(obj.creator)

    def get_amounts(self, obj: Order) -> dict[str, Any]:
        return {
            "subtotal": money(obj.subtotal_paise),
            "platformFee": money(obj.platform_fee_paise),
            "gst": money(obj.gst_paise),
            "tdsDeducted": money(obj.tds_paise),
            "creatorPayout": money(obj.creator_payout_paise),
            "brandTotal": money(obj.brand_total_paise),
        }

    def get_cancelReason(self, obj: Order) -> str | None:  # noqa: N802
        if hasattr(obj, "cancel_reason"):
            reason = obj.cancel_reason
        else:  # an order loaded outside orders_visible_to (e.g. straight after a state change)
            event = obj.events.filter(event="cancel").order_by("-created_at").first()
            reason = event.reason if event else None
        return reason or None

    def get_review(self, obj: Order) -> dict[str, Any] | None:
        try:
            review = obj.review
        except Review.DoesNotExist:
            return None
        return {"stars": review.stars, "text": review.text, "createdAt": review.created_at}

    def get_allowedActions(self, obj: Order) -> list[str]:  # noqa: N802
        request = self.context.get("request")
        role = getattr(getattr(request, "user", None), "role", None)
        return state_machine.allowed_events(obj, role) if role else []


class DeliverableOutput(serializers.ModelSerializer):
    contentUrl = serializers.SerializerMethodField()  # noqa: N815
    file = serializers.SerializerMethodField()
    submittedAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = Deliverable
        fields = ("id", "version", "contentUrl", "file", "note", "feedback", "submittedAt")

    def get_contentUrl(self, obj: Deliverable) -> str | None:  # noqa: N802
        return obj.content_url or None

    def get_file(self, obj: Deliverable) -> dict[str, Any] | None:
        u = obj.upload
        if u is None:
            return None
        # Private file: fetch a short-lived link from GET /v1/uploads/{uploadId}/download-url/
        return {
            "uploadId": str(u.id),
            "fileName": u.original_filename or None,
            "contentType": u.content_type,
            "size": u.size_bytes,
        }


class DeliverableInput(StrictSerializer):
    """Send exactly one of: contentUrl (https link) or fileUploadId (a finished `deliverable` upload)."""

    contentUrl = HttpsURLField(max_length=1000, required=False)  # noqa: N815
    fileUploadId = serializers.UUIDField(required=False)  # noqa: N815
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if bool(attrs.get("contentUrl")) == bool(attrs.get("fileUploadId")):
            raise serializers.ValidationError("Send exactly one of contentUrl or fileUploadId.")
        return attrs


class FeedbackInput(StrictSerializer):
    feedback = serializers.CharField(max_length=4000)


class ReasonInput(StrictSerializer):
    reason = serializers.CharField(max_length=2000, min_length=5)


class ReviewInput(StrictSerializer):
    stars = serializers.IntegerField(min_value=1, max_value=5)
    text = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class ReviewOutput(serializers.ModelSerializer):
    brandName = serializers.CharField(source="brand.name")  # noqa: N815
    date = serializers.DateTimeField(source="created_at")

    class Meta:
        model = Review
        fields = ("id", "stars", "text", "brandName", "date")


class OrderListParams(StrictSerializer):
    status = serializers.ChoiceField(choices=OrderStatus.choices, required=False)
    limit = serializers.IntegerField(min_value=1, max_value=50, required=False)
    cursor = serializers.CharField(max_length=500, required=False)


class DisputeCreateInput(StrictSerializer):
    reason = serializers.CharField(max_length=4000, min_length=5)
    kind = serializers.ChoiceField(
        choices=[("dispute", "Dispute"), ("payment_complaint", "Payment Complaint")],
        default="dispute",
        required=False,
    )
    evidenceUploadIds = serializers.ListField(  # noqa: N815
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )


class DisputeResponseInput(StrictSerializer):
    statement = serializers.CharField(max_length=4000, min_length=5)
    evidenceUploadIds = serializers.ListField(  # noqa: N815
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )


class DisputeDetailOutput(serializers.ModelSerializer):
    id = serializers.UUIDField()
    orderId = serializers.UUIDField(source="order_id")  # noqa: N815
    openedById = serializers.UUIDField(source="opened_by_id")  # noqa: N815
    kind = serializers.CharField()
    reason = serializers.CharField()
    evidenceUploadIds = serializers.JSONField(source="evidence_upload_ids")  # noqa: N815
    slaDueAt = serializers.DateTimeField(source="sla_due_at")  # noqa: N815
    counterpartyStatement = serializers.CharField(source="counterparty_statement")  # noqa: N815
    counterpartyStatementAt = serializers.DateTimeField(source="counterparty_statement_at")  # noqa: N815
    counterpartyUploadIds = serializers.JSONField(source="counterparty_upload_ids")  # noqa: N815
    status = serializers.CharField()
    resolution = serializers.CharField()
    resolvedById = serializers.UUIDField(source="resolved_by_id", allow_null=True)  # noqa: N815
    resolvedAt = serializers.DateTimeField(source="resolved_at", allow_null=True)  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = Dispute
        fields = (
            "id",
            "orderId",
            "openedById",
            "kind",
            "reason",
            "evidenceUploadIds",
            "slaDueAt",
            "counterpartyStatement",
            "counterpartyStatementAt",
            "counterpartyUploadIds",
            "status",
            "resolution",
            "resolvedById",
            "resolvedAt",
            "createdAt",
        )


class PaymentClaimInput(StrictSerializer):
    utr = serializers.CharField(max_length=64)
    amount = MoneyField()

    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, dict) and "amount" in data:
            raw_amt = data["amount"]
            if isinstance(raw_amt, (bool, float)) or (isinstance(raw_amt, str) and "." in raw_amt):
                raise serializers.ValidationError({"amount": ["Enter a whole number in paise."]})
        return super().to_internal_value(data)

    def validate_utr(self, value: str) -> str:
        return normalize_12_digit_utr(value)


class PaymentClaimOutput(serializers.Serializer):
    order = OrderOutput()
    ticket = SupportTicketDetailOutput()
    orderId = serializers.UUIDField()  # noqa: N815
    orderStatus = serializers.CharField()  # noqa: N815
    paymentStatus = serializers.CharField()  # noqa: N815
    utr = serializers.CharField()
    amount = serializers.DictField()
    claimedAt = serializers.DateTimeField()  # noqa: N815
