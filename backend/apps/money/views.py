from django.conf import settings
from django.db.models import Prefetch
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.brands.views import my_brand
from apps.core.exceptions import Forbidden, NotFound
from apps.creators.serializers import money
from apps.creators.views import _my_creator
from apps.identity.permissions import IsBrand, IsCreator
from apps.kyc.services import require_verified as require_kyc
from apps.money import services
from apps.money.models import PaymentReceipt, WithdrawalRequest
from apps.money.serializers import (
    CheckoutSessionOutput,
    CreatorPayoutSummaryOutput,
    CreatorWalletOutput,
    PaymentCheckoutInput,
    PaymentReceiptOutput,
    PaymentVerifyInput,
    WithdrawalInput,
    WithdrawalOutput,
)
from apps.money.signatures import PaymentsNotConfigured, check_checkout_signature, check_webhook_signature


class CheckoutView(APIView):
    permission_classes = [IsBrand]
    throttle_scope = "writes"

    @extend_schema(request=PaymentCheckoutInput, responses={201: CheckoutSessionOutput})
    def post(self, request: Request) -> Response:
        require_kyc(request.user)
        if not getattr(settings, "RAZORPAY_ENABLED", False):
            raise PaymentsNotConfigured()
        data = PaymentCheckoutInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data

        brand = my_brand(request)
        session, orders = services.initiate_checkout(
            brand=brand,
            actor=request.user,
            order_id=validated.get("orderId"),
            package_id=validated.get("packageId"),
            currency=validated.get("currency", "INR"),
            usage_rights=validated.get("usageRights"),
        )

        key = getattr(settings, "RAZORPAY_KEY_ID", "rzp_test_collabmarketplace")
        return Response(
            {
                "sessionId": str(session.id),
                "gateway": "razorpay",
                "orderId": session.gateway_order_id,
                "razorpayOrderId": session.gateway_order_id,
                "amount": money(session.amount_paise),
                "amountPaise": session.amount_paise,
                "currency": session.currency,
                "key": key,
                "keyId": key,
                "brand": {
                    "name": brand.name,
                    "email": getattr(brand.owner, "email", ""),
                },
                "orders": [str(o.id) for o in orders],
            },
            status=status.HTTP_201_CREATED,
        )


def _handle_webhook(raw_body: bytes, signature: str, validated: dict) -> Response:
    check_webhook_signature(raw_body=raw_body, signature=signature)
    event = validated.get("event", "")
    if event == "payment.captured":
        entity = (validated.get("payload") or {}).get("payment", {}).get("entity", {})
        gateway_order_id = entity.get("order_id") or ""
        payment_id = entity.get("id") or ""
        if not gateway_order_id or not payment_id:
            raise NotFound("Missing orderId or paymentId for verification.")
        receipt = services.verify_payment(
            gateway_order_id=gateway_order_id,
            payment_id=payment_id,
            signature=signature,
            brand=None,
            metadata=validated.get("payload"),
        )
        return Response(PaymentReceiptOutput(receipt).data)
    elif event == "payment.failed":
        entity = (validated.get("payload") or {}).get("payment", {}).get("entity", {})
        gateway_order_id = entity.get("order_id") or ""
        payment_id = entity.get("id") or ""
        services.handle_payment_failed(
            gateway_order_id=gateway_order_id,
            payment_id=payment_id,
            payload=entity,
        )
        return Response({"received": True, "event": "payment.failed"})
    elif event == "refund.processed":
        payload = validated.get("payload") or {}
        refund_entity = payload.get("refund", {}).get("entity", {})
        payment_entity = payload.get("payment", {}).get("entity", {})
        refund_id = refund_entity.get("id") or ""
        payment_id = refund_entity.get("payment_id") or payment_entity.get("id") or ""
        services.handle_refund_processed(
            refund_id=refund_id,
            payment_id=payment_id,
            payload=payload,
        )
        return Response({"received": True, "event": "refund.processed"})
    else:
        return Response({"received": True, "ignored": True})


class PaymentWebhookView(APIView):
    """Dedicated endpoint for Razorpay webhooks."""

    permission_classes = [AllowAny]
    throttle_scope = "writes"

    def post(self, request: Request) -> Response:
        if not getattr(settings, "RAZORPAY_ENABLED", False):
            raise PaymentsNotConfigured()
        raw_body = request._request.body
        webhook_signature = request.headers.get("X-Razorpay-Signature", "")
        data = PaymentVerifyInput(data=request.data)
        data.is_valid(raise_exception=True)
        return _handle_webhook(raw_body=raw_body, signature=webhook_signature, validated=data.validated_data)


class PaymentVerifyView(APIView):
    """Two callers, both of which must prove the payment happened:
    - Razorpay's webhook: signed body (X-Razorpay-Signature), no user.
    - The paying brand's browser after Razorpay Checkout: signed order|payment ids, and the session must be theirs.
    """

    permission_classes = [AllowAny]
    throttle_scope = "writes"

    @extend_schema(request=PaymentVerifyInput, responses={200: PaymentReceiptOutput})
    def post(self, request: Request) -> Response:
        if not getattr(settings, "RAZORPAY_ENABLED", False):
            raise PaymentsNotConfigured()
        raw_body = request._request.body  # read before DRF parses it: the webhook signature covers these bytes
        webhook_signature = request.headers.get("X-Razorpay-Signature", "")
        data = PaymentVerifyInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data

        if webhook_signature or validated.get("event"):
            return _handle_webhook(raw_body=raw_body, signature=webhook_signature, validated=validated)

        brand = getattr(request.user, "brand", None) if getattr(request.user, "is_authenticated", False) else None
        if brand is None:
            raise Forbidden("Sign in as the paying brand to confirm a payment.")
        gateway_order_id = validated.get("razorpayOrderId") or validated.get("orderId") or ""
        payment_id = validated.get("razorpayPaymentId") or validated.get("paymentId") or ""
        signature = validated.get("razorpaySignature") or validated.get("signature") or ""
        check_checkout_signature(razorpay_order_id=gateway_order_id, payment_id=payment_id, signature=signature)

        if not gateway_order_id or not payment_id:
            raise NotFound("Missing orderId or paymentId for verification.")

        receipt = services.verify_payment(
            gateway_order_id=gateway_order_id,
            payment_id=payment_id,
            signature=signature,
            brand=brand,
            metadata=validated.get("payload"),
        )
        return Response(PaymentReceiptOutput(receipt).data)


def _creator_payouts(creator):  # type: ignore[no-untyped-def]
    return (
        WithdrawalRequest.objects.select_related("creator", "creator__user", "creator__user__kyc")
        .filter(creator=creator)
        .order_by("-created_at")[:50]
    )


class CreatorWalletView(APIView):
    permission_classes = [IsCreator]
    throttle_scope = "user"

    @extend_schema(responses=CreatorWalletOutput)
    def get(self, request: Request) -> Response:
        creator = _my_creator(request)
        wallet, pending_paise = services.get_or_sync_wallet(creator)
        transactions = wallet.transactions.all()[:50]
        return Response(
            CreatorWalletOutput(
                {
                    "wallet": wallet,
                    "pending_paise": pending_paise,
                    "transactions": transactions,
                }
            ).data
        )


class CreatorPayoutOverviewView(APIView):
    permission_classes = [IsCreator]
    throttle_scope = "user"

    @extend_schema(responses=CreatorPayoutSummaryOutput)
    def get(self, request: Request) -> Response:
        creator = _my_creator(request)
        wallet, pending_paise = services.get_or_sync_wallet(creator)
        transactions = wallet.transactions.all()[:50]
        return Response(
            CreatorPayoutSummaryOutput(
                {
                    "creator": creator,
                    "wallet": wallet,
                    "pending_paise": pending_paise,
                    "transactions": transactions,
                    "payouts": _creator_payouts(creator),
                }
            ).data
        )


class CreatorPayoutListView(APIView):
    """List creator's own payouts/withdrawals including UPI ID and UTR."""

    permission_classes = [IsCreator]
    throttle_scope = "user"

    @extend_schema(responses=WithdrawalOutput(many=True))
    def get(self, request: Request) -> Response:
        creator = _my_creator(request)
        return Response(WithdrawalOutput(_creator_payouts(creator), many=True).data)


class WithdrawalRequestView(APIView):
    permission_classes = [IsCreator]
    throttle_scope = "writes"

    @extend_schema(responses=WithdrawalOutput(many=True))
    def get(self, request: Request) -> Response:
        creator = _my_creator(request)
        return Response(WithdrawalOutput(_creator_payouts(creator), many=True).data)

    @extend_schema(request=WithdrawalInput, responses={201: WithdrawalOutput})
    def post(self, request: Request) -> Response:
        if not settings.PAYOUTS_ENABLED:
            # Payouts aren't live (no money can leave yet); don't collect bank/UPI details for nothing.
            raise Forbidden("Withdrawals aren't available yet.", code="PAYOUTS_NOT_LIVE")
        data = WithdrawalInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data

        amount_paise = validated.get("amount") or validated.get("amountPaise")
        if amount_paise is None:
            amount_paise = 0

        creator = _my_creator(request)
        withdrawal = services.request_withdrawal(
            creator=creator,
            amount_paise=amount_paise,
            payout_method=validated["payoutMethod"],
            payout_details=validated["payoutDetails"],
        )
        return Response(WithdrawalOutput(withdrawal).data, status=status.HTTP_201_CREATED)


class BrandPaymentsHistoryView(APIView):
    """Brand's payment history across mark-paid, mark-sent, refund, and submitted claims."""

    permission_classes = [IsBrand]
    throttle_scope = "user"

    @extend_schema(responses=None)
    def get(self, request: Request) -> Response:
        from apps.orders.models import Order, PaymentStatus

        brand = my_brand(request)
        orders = (
            Order.objects.filter(brand=brand)
            .select_related("creator", "brand")
            .prefetch_related(Prefetch("receipts", queryset=PaymentReceipt.objects.order_by("-created_at")), "payouts")
            .order_by("-created_at")
        )
        entries: list[dict[str, object]] = []
        for order in orders:
            creator_name = order.creator.display_name if order.creator else ""
            if order.payment_status == PaymentStatus.SUBMITTED:
                ts = order.payment_claimed_at or order.updated_at
                amt = order.payment_claimed_amount_paise or order.brand_total_paise
                entries.append(
                    {
                        "type": "payment_claim",
                        "event": "payment_claim_submitted",
                        "status": "submitted",
                        "orderId": str(order.id),
                        "orderTitle": order.title,
                        "creatorName": creator_name,
                        "amount": money(amt),
                        "utr": order.payment_utr or None,
                        "timestamp": ts,
                        "createdAt": ts,
                    }
                )

            receipts = order.receipts.all()  # prefetched newest first: no query per order
            receipt = receipts[0] if receipts else None
            if receipt or order.funded_at:
                ts = order.funded_at or (receipt.created_at if receipt else order.updated_at)
                amt = receipt.amount_paise if receipt else order.brand_total_paise
                utr = (receipt.gateway_payment_id if receipt else "") or order.payment_utr or None
                entries.append(
                    {
                        "type": "mark_paid",
                        "event": "payment_confirmed",
                        "status": "paid",
                        "orderId": str(order.id),
                        "orderTitle": order.title,
                        "creatorName": creator_name,
                        "amount": money(amt),
                        "utr": utr,
                        "paidAt": ts,
                        "timestamp": ts,
                        "createdAt": ts,
                    }
                )

            for payout in order.payouts.all():
                if payout.status in ("paid", "released", "completed"):
                    details = payout.payout_details if isinstance(payout.payout_details, dict) else {}
                    ts = payout.processed_at or payout.updated_at
                    utr = details.get("utr") or details.get("reference") or None
                    entries.append(
                        {
                            "type": "mark_sent",
                            "event": "payout_sent",
                            "status": "released",
                            "payoutId": str(payout.id),
                            "orderId": str(order.id),
                            "orderTitle": order.title,
                            "creatorName": creator_name,
                            "amount": money(payout.amount_paise),
                            "utr": utr,
                            "note": details.get("note") or None,
                            "sentAt": ts,
                            "timestamp": ts,
                            "createdAt": ts,
                        }
                    )

            if order.payment_status == PaymentStatus.REFUNDED or order.refunded_at:
                ts = order.refunded_at or order.updated_at
                amt = order.refund_amount_paise if order.refund_amount_paise is not None else order.brand_total_paise
                entries.append(
                    {
                        "type": "refund",
                        "event": "order_refunded",
                        "status": "refunded",
                        "orderId": str(order.id),
                        "orderTitle": order.title,
                        "creatorName": creator_name,
                        "amount": money(amt),
                        "utr": order.refund_utr or None,
                        "note": order.refund_note or None,
                        "refundedAt": ts,
                        "timestamp": ts,
                        "createdAt": ts,
                    }
                )

        entries.sort(key=lambda item: item["timestamp"], reverse=True)  # type: ignore[arg-type, return-value]
        return Response(entries)
