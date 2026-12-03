import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.identity.models import AdminRole, AuditLog, Role, User
from apps.identity.services import issue_admin_tokens
from apps.messaging.models import Conversation
from apps.money.models import PaymentReceipt, WithdrawalRequest
from apps.notifications.models import Notification
from apps.orders import services as order_services
from apps.orders.models import Order, OrderStatus, PaymentStatus, SourceType
from apps.support.models import TicketTopic
from tests.fixtures import USAGE_RIGHTS

pytestmark = pytest.mark.django_db


def _make_admin(role: str = AdminRole.SUPER_ADMIN) -> tuple[APIClient, User]:
    admin = User.objects.create_user(
        email=f"upi_admin_{role}_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=role,
        is_staff=True,
    )
    client = APIClient()
    tokens = issue_admin_tokens(admin)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.access}")
    return client, admin


def _create_order(
    brand_user: User,
    creator_user: User,
    *,
    subtotal_paise: int = 200_000,
    title: str = "Manual UPI Flow Order",
    status: str = OrderStatus.AWAITING_PAYMENT,
) -> Order:
    order = order_services.create_order(
        actor=brand_user,
        brand=brand_user.brand,
        creator=creator_user.creator,
        source_type=SourceType.BID,
        source_id=uuid.uuid4(),
        title=title,
        deliverables="1x Instagram Reel",
        brief="Manual UPI payment test brief",
        subtotal_paise=subtotal_paise,
        delivery_days=5,
        usage_rights=USAGE_RIGHTS,
    )
    if status != OrderStatus.AWAITING_PAYMENT:
        order_services.system_event(order_id=order.id, event="fund")
        order.refresh_from_db()
    return order


def test_order_price_matches_bid_and_offer_and_exposed_on_lists(
    brand: APIClient, creator: APIClient, campaign_payload: dict[str, Any]
) -> None:
    # 1. Campaign bid select sets order price = bid.price_paise (NOT campaign budgetMax)
    camp_resp = brand.post(
        "/v1/campaigns/",
        {**campaign_payload, "budgetMin": 200_000, "budgetMax": 1_500_000},
        format="json",
    )
    assert camp_resp.status_code == 201, camp_resp.json()
    camp_id = camp_resp.json()["data"]["id"]

    bid_resp = creator.post(
        f"/v1/campaigns/{camp_id}/bids/",
        {"price": 450_000, "message": "Great fit", "deliveryDays": 4},
        format="json",
    )
    assert bid_resp.status_code == 201, bid_resp.json()
    bid_id = bid_resp.json()["data"]["id"]

    select_resp = brand.post(f"/v1/campaigns/{camp_id}/bids/{bid_id}/select/", {}, format="json")
    assert select_resp.status_code == 201, select_resp.json()
    bid_order = select_resp.json()["data"]
    assert bid_order["status"] == OrderStatus.AWAITING_PAYMENT
    assert bid_order["paymentStatus"] == PaymentStatus.UNPAID
    assert bid_order["price"] == {"amount": 450_000, "currency": "INR"}

    # 2. Direct offer acceptance sets order price = agreed offer budget
    offer_resp = brand.post(
        "/v1/offers/",
        {
            "creatorId": str(creator.user.creator.id),
            "budget": 325_000,
            "deliverable": "1x YouTube Short",
            "message": "Direct offer agreement",
            "deadline": (timezone.now() + timedelta(days=7)).isoformat(),
            "usageRights": USAGE_RIGHTS,
        },
        format="json",
    )
    assert offer_resp.status_code == 201, offer_resp.json()
    offer_id = offer_resp.json()["data"]["id"]

    acc_resp = creator.patch(f"/v1/creators/me/offers/{offer_id}/", {"status": "accepted"}, format="json")
    assert acc_resp.status_code == 200, acc_resp.json()
    offer_order = acc_resp.json()["data"]["order"]
    assert offer_order["price"] == {"amount": 325_000, "currency": "INR"}

    # 3. GET /v1/orders/ and GET /v1/creators/me/orders/ both return price & paymentStatus
    brand_orders = brand.get("/v1/orders/").json()["data"]
    creator_orders = creator.get("/v1/creators/me/orders/").json()["data"]
    assert {o["id"]: o["price"] for o in brand_orders} == {
        bid_order["id"]: {"amount": 450_000, "currency": "INR"},
        offer_order["id"]: {"amount": 325_000, "currency": "INR"},
    }
    assert {o["id"]: o["price"] for o in creator_orders} == {
        bid_order["id"]: {"amount": 450_000, "currency": "INR"},
        offer_order["id"]: {"amount": 325_000, "currency": "INR"},
    }
    assert all(o["paymentStatus"] == "unpaid" for o in brand_orders + creator_orders)


def test_payment_claim_validations_permissions_and_duplicate_utr(
    brand: APIClient, creator: APIClient, make_brand: Any
) -> None:
    super_client, super_admin = _make_admin(AdminRole.SUPER_ADMIN)
    order = _create_order(brand.user, creator.user, subtotal_paise=200_000, title="Skincare Reel Deal")
    order2 = _create_order(brand.user, creator.user, subtotal_paise=200_000, title="Second Deal")
    other_brand = make_brand("Other Brand")

    # Creator cannot claim brand payment
    assert (
        creator.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "123456789012", "amount": order.subtotal_paise},
            format="json",
        ).status_code
        == 403
    )
    # Unrelated brand gets 404
    assert (
        other_brand.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "123456789012", "amount": order.subtotal_paise},
            format="json",
        ).status_code
        == 404
    )

    # UTR must be strictly 12 digits (^\d{12}$)
    for bad_utr in ("UTR123456789", "12345", "1234567890123", "12345678901a", ""):
        bad_resp = brand.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": bad_utr, "amount": order.subtotal_paise},
            format="json",
        )
        assert bad_resp.status_code == 400
        assert "utr" in bad_resp.json()["error"]["details"]

    # Amount mismatch -> 400 validation error
    for bad_amt in (0, -500, 50, "2000.00", order.subtotal_paise - 100, order.brand_total_paise + 100):
        bad_resp = brand.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "123456789012", "amount": bad_amt},
            format="json",
        )
        assert bad_resp.status_code == 400
        assert "amount" in bad_resp.json()["error"]["details"]

    # Valid payment claim -> sets paymentStatus="submitted", notifies super admin, creates payments ticket
    ok_claim = brand.post(
        f"/v1/orders/{order.id}/payment-claim/",
        {"utr": " 123456789012 ", "amount": order.subtotal_paise},
        format="json",
    )
    assert ok_claim.status_code == 201, ok_claim.json()
    cdata = ok_claim.json()["data"]
    assert cdata["paymentStatus"] == PaymentStatus.SUBMITTED
    assert cdata["order"]["paymentStatus"] == PaymentStatus.SUBMITTED
    assert cdata["utr"] == "123456789012"
    assert cdata["ticket"]["topic"] == TicketTopic.PAYMENTS
    assert cdata["ticket"]["subject"] == "Escrow payment 123456789012: Skincare Reel Deal"
    assert Notification.objects.filter(
        user=super_admin, type="payment_claim_submitted", data__orderId=str(order.id)
    ).exists()

    # Duplicate UTR used on another order -> 409 UTR_ALREADY_USED
    dup_resp = brand.post(
        f"/v1/orders/{order2.id}/payment-claim/",
        {"utr": "123456789012", "amount": order2.subtotal_paise},
        format="json",
    )
    assert dup_resp.status_code == 409
    assert dup_resp.json()["error"]["code"] == "UTR_ALREADY_USED"

    # Payments support ticket directly for an order works cleanly with requested subject format
    ticket_resp = brand.post(
        "/v1/support/tickets/",
        {
            "topic": "payments",
            "orderId": str(order2.id),
            "subject": "Escrow payment 987654321098: Second Deal",
            "message": "Paid via UPI, attaching UTR for escrow verification.",
        },
        format="json",
    )
    assert ticket_resp.status_code == 201, ticket_resp.json()
    assert ticket_resp.json()["data"]["topic"] == "payments"
    assert ticket_resp.json()["data"]["orderId"] == str(order2.id)

    # Funded order cannot receive payment claim -> 409
    funded = _create_order(brand.user, creator.user, status=OrderStatus.FUNDED)
    conflict = brand.post(
        f"/v1/orders/{funded.id}/payment-claim/",
        {"utr": "555555555555", "amount": funded.subtotal_paise},
        format="json",
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "INVALID_STATUS"
    _ = super_client


def test_end_to_end_upi_flow_reject_mark_paid_approve_brand_confirmed_mark_sent_earnings_brand_history(
    brand: APIClient, creator: APIClient
) -> None:
    cr_profile = creator.user.creator
    cr_profile.upi_id = "creator.upi@okhdfcbank"
    cr_profile.save(update_fields=["upi_id"])
    creator.user.phone = "+919876543210"
    creator.user.save(update_fields=["phone"])

    super_client, super_admin = _make_admin(AdminRole.SUPER_ADMIN)
    order = _create_order(brand.user, creator.user, subtotal_paise=200_000, title="Monsoon Launch Campaign")

    # 1. Brand submits claim with wrong UTR -> Super admin rejects -> paymentStatus resets to "unpaid", brand notified
    claim1 = brand.post(
        f"/v1/orders/{order.id}/payment-claim/",
        {"utr": "111122223333", "amount": order.subtotal_paise},
        format="json",
    )
    assert claim1.status_code == 201

    rej_resp = super_client.post(
        f"/v1/admin/finance/orders/{order.id}/payment-claim/reject/",
        {"reason": "UTR not found in bank statement, please verify digits"},
        format="json",
    )
    assert rej_resp.status_code == 200, rej_resp.json()
    assert rej_resp.json()["data"]["order"]["paymentStatus"] == PaymentStatus.UNPAID
    assert Notification.objects.filter(user=brand.user, type="payment_claim_rejected").exists()

    # Brand resends corrected claim
    claim2 = brand.post(
        f"/v1/orders/{order.id}/payment-claim/",
        {"utr": "412345678901", "amount": order.subtotal_paise},
        format="json",
    )
    assert claim2.status_code == 201

    # 2. Super admin confirms payment (mark-paid) -> funded, paymentStatus="paid", chat opens, exact notifications
    paid_at = (timezone.now() - timedelta(minutes=5)).replace(microsecond=0)
    mp_resp = super_client.post(
        f"/v1/admin/finance/orders/{order.id}/mark-paid/",
        {
            "utr": "412345678901",
            "amount": order.subtotal_paise,
            "paidAt": paid_at.isoformat(),
            "note": "Verified on Kotak UPI statement",
        },
        format="json",
    )
    assert mp_resp.status_code == 200, mp_resp.json()
    mp_data = mp_resp.json()["data"]
    assert mp_data["order"]["status"] == OrderStatus.FUNDED
    assert mp_data["order"]["paymentStatus"] == PaymentStatus.PAID
    assert mp_data["receipt"]["paymentId"] == "412345678901"
    assert mp_data["receipt"]["amount"]["amount"] == order.subtotal_paise

    order.refresh_from_db()
    assert order.funded_at == paid_at
    assert Conversation.objects.filter(brand=order.brand, creator=order.creator).exists()

    brand_notif = Notification.objects.filter(user=brand.user, type="order_funded").latest("created_at")
    creator_notif = Notification.objects.filter(user=creator.user, type="order_funded").latest("created_at")
    assert brand_notif.title == "Payment received, the deal is in escrow"
    assert creator_notif.title == "Brand has paid, you can start"

    # Audit log for mark-paid records admin, amount, utr
    mp_audit = AuditLog.objects.get(action="order.mark_paid", entity_id=str(order.id))
    assert mp_audit.actor_id == super_admin.id
    assert mp_audit.detail["amountPaise"] == order.subtotal_paise
    assert mp_audit.detail["utr"] == "412345678901"

    # 3. Creator submits deliverable; Brand approves -> "approved", NO auto payout release, notification & payout row
    assert (
        creator.post(
            f"/v1/orders/{order.id}/deliverables/",
            {"contentUrl": "https://example.com/reel-v1", "note": "Draft uploaded"},
            format="json",
        ).status_code
        == 201
    )
    app_resp = brand.post(f"/v1/orders/{order.id}/approve/", {}, format="json")
    assert app_resp.status_code == 200, app_resp.json()
    assert app_resp.json()["data"]["status"] == OrderStatus.APPROVED
    assert app_resp.json()["data"]["paymentStatus"] == PaymentStatus.PAID

    order.refresh_from_db()
    assert order.completed_at is None and order.released_at is None

    payout = WithdrawalRequest.objects.get(order=order, creator=cr_profile)
    assert payout.status == "pending"
    assert payout.amount_paise == order.subtotal_paise
    assert payout.processed_at is None

    app_notif = Notification.objects.filter(user=creator.user, type="order_approved").latest("created_at")
    assert app_notif.title == "Approved. Linkloom will send ₹2000 to your UPI ID"

    # Creator earnings shows approved-but-unpaid item as "pending"
    earnings_before = creator.get("/v1/creators/me/earnings/").json()["data"]
    pending_item = next(it for it in earnings_before["items"] if it["orderId"] == str(order.id))
    assert pending_item["status"] == "pending"
    assert pending_item["amount"]["amount"] == order.subtotal_paise

    # 4. Admin payouts list shows creator, amount, upiId, mobile, order, brand, status
    payouts_list = super_client.get("/v1/admin/finance/payouts/?status=pending").json()["data"]
    row = next(p for p in payouts_list if p["id"] == str(payout.id))
    assert row["creator"]["name"] == cr_profile.display_name
    assert row["amount"]["amount"] == order.subtotal_paise
    assert row["upiId"] == "creator.upi@okhdfcbank"
    assert row["mobile"] == "+919876543210"
    assert row["order"]["id"] == str(order.id)
    assert row["brand"]["name"] == brand.user.brand.name
    assert row["status"] == "pending"
    assert row["brandConfirmed"] is False

    # 5. Super admin records brand-confirmed
    bc_resp = super_client.post(
        f"/v1/admin/finance/payouts/{payout.id}/brand-confirmed/",
        {"note": "Confirmed on WhatsApp with brand manager"},
        format="json",
    )
    assert bc_resp.status_code == 200, bc_resp.json()
    assert bc_resp.json()["data"]["payout"]["brandConfirmed"] is True
    assert bc_resp.json()["data"]["payout"]["brandConfirmedNote"] == "Confirmed on WhatsApp with brand manager"

    # 6. Super admin marks payout sent -> payout status="paid", order paymentStatus="released" & status="completed"
    sent_at = timezone.now().replace(microsecond=0)
    ms_resp = super_client.post(
        f"/v1/admin/finance/payouts/{payout.id}/mark-sent/",
        {"utr": "512345678909", "sentAt": sent_at.isoformat(), "note": "Sent via ICICI UPI"},
        format="json",
    )
    assert ms_resp.status_code == 200, ms_resp.json()
    ms_payout = ms_resp.json()["data"]["payout"]
    assert ms_payout["status"] == "paid"
    assert ms_payout["utr"] == "512345678909"
    assert ms_payout["note"] == "Sent via ICICI UPI"

    order.refresh_from_db()
    assert order.status == OrderStatus.COMPLETED
    assert order.payment_status == PaymentStatus.RELEASED

    sent_notif = Notification.objects.filter(user=creator.user, type="payout_sent").latest("created_at")
    assert sent_notif.title == "₹2000 sent to your UPI ID"

    # Audit log for mark-sent records admin, amount, utr
    ms_audit = AuditLog.objects.get(action="payout.mark_sent", entity_id=str(payout.id))
    assert ms_audit.actor_id == super_admin.id
    assert ms_audit.detail["amountPaise"] == payout.amount_paise
    assert ms_audit.detail["utr"] == "512345678909"

    # Creator earnings now shows item as "paid" with UTR & history includes mark-paid and mark-sent
    earnings_after = creator.get("/v1/creators/me/earnings/").json()["data"]
    paid_item = next(it for it in earnings_after["items"] if it["orderId"] == str(order.id))
    assert paid_item["status"] == "paid"
    assert paid_item["utr"] == "512345678909"
    assert {h["type"] for h in earnings_after["history"]} >= {"mark_paid", "mark_sent"}

    # Brand payments history includes mark-paid & mark-sent
    brand_history = brand.get("/v1/brands/me/payments/").json()["data"]
    assert {(h["type"], h["utr"]) for h in brand_history if h["orderId"] == str(order.id)} == {
        ("mark_paid", "412345678901"),
        ("mark_sent", "512345678909"),
    }


def test_refund_flow_audit_log_brand_history_and_creator_earnings(brand: APIClient, creator: APIClient) -> None:
    super_client, super_admin = _make_admin(AdminRole.SUPER_ADMIN)
    order = _create_order(brand.user, creator.user, subtotal_paise=250_000, title="Refundable Order")

    # Mark paid first
    assert (
        super_client.post(
            f"/v1/admin/finance/orders/{order.id}/mark-paid/",
            {"utr": "611122223333", "amount": order.subtotal_paise},
            format="json",
        ).status_code
        == 200
    )
    assert PaymentReceipt.objects.filter(order=order, gateway_payment_id="611122223333").exists()

    # Refund with {utr, amount, note} -> order status="cancelled", paymentStatus="refunded", brand notified
    refund_resp = super_client.post(
        f"/v1/admin/finance/orders/{order.id}/refund/",
        {"utr": "799988887777", "amount": order.subtotal_paise, "note": "Creator unable to deliver on time"},
        format="json",
    )
    assert refund_resp.status_code == 200, refund_resp.json()
    rdata = refund_resp.json()["data"]["order"]
    assert rdata["status"] == OrderStatus.CANCELLED
    assert rdata["paymentStatus"] == PaymentStatus.REFUNDED
    assert rdata["refundUtr"] == "799988887777"

    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELLED
    assert order.payment_status == PaymentStatus.REFUNDED
    assert order.refund_utr == "799988887777"
    assert order.refund_amount_paise == order.subtotal_paise
    assert order.refund_note == "Creator unable to deliver on time"

    assert Notification.objects.filter(user=brand.user, type="order_refunded", data__orderId=str(order.id)).exists()

    # Audit log for refund records admin, amount, utr
    ref_audit = AuditLog.objects.get(action="escrow.refund", entity_id=str(order.id))
    assert ref_audit.actor_id == super_admin.id
    assert ref_audit.detail["amountPaise"] == order.subtotal_paise
    assert ref_audit.detail["utr"] == "799988887777"

    # Both brand payments history and creator earnings history reflect mark-paid & refund
    brand_history = brand.get("/v1/brands/me/payments/").json()["data"]
    assert {(h["type"], h["utr"]) for h in brand_history if h["orderId"] == str(order.id)} == {
        ("mark_paid", "611122223333"),
        ("refund", "799988887777"),
    }

    creator_history = creator.get("/v1/creators/me/earnings/").json()["data"]["history"]
    assert {h["type"] for h in creator_history if h["orderId"] == str(order.id)} == {"mark_paid", "refund"}
    # Creator cannot access brand payments history
    assert creator.get("/v1/brands/me/payments/").status_code == 403
