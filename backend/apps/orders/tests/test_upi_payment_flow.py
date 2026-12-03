import uuid
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.identity.models import AdminRole, Role, User
from apps.identity.services import issue_admin_tokens
from apps.messaging.models import Conversation
from apps.money.models import PaymentReceipt, WithdrawalRequest
from apps.notifications.models import Notification
from apps.orders import services as order_services
from apps.orders.models import Order, OrderStatus, SourceType
from apps.support.models import SupportTicket, TicketTopic
from tests.fixtures import USAGE_RIGHTS

pytestmark = pytest.mark.django_db


def _make_admin(role: str = AdminRole.FINANCE) -> tuple[APIClient, User]:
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


def _create_order(brand_user: User, creator_user: User, status: str = OrderStatus.AWAITING_PAYMENT) -> Order:
    order = order_services.create_order(
        actor=brand_user,
        brand=brand_user.brand,
        creator=creator_user.creator,
        source_type=SourceType.BID,
        source_id=uuid.uuid4(),
        title="Manual UPI Flow Order",
        deliverables="1x Instagram Reel",
        brief="Manual UPI payment test brief",
        subtotal_paise=200_000,
        delivery_days=5,
        usage_rights=USAGE_RIGHTS,
    )
    if status != OrderStatus.AWAITING_PAYMENT:
        order_services.system_event(order_id=order.id, event="fund")
        order.refresh_from_db()
    return order


def test_payment_claim_validations_and_permissions(brand: APIClient, creator: APIClient, make_brand: Any) -> None:
    order = _create_order(brand.user, creator.user, status=OrderStatus.AWAITING_PAYMENT)
    other_brand = make_brand("Other Brand")

    # Creator cannot claim brand payment
    assert (
        creator.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "UTR123456789", "amount": order.brand_total_paise},
            format="json",
        ).status_code
        == 403
    )
    # Unrelated brand gets 404
    assert (
        other_brand.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "UTR123456789", "amount": order.brand_total_paise},
            format="json",
        ).status_code
        == 404
    )

    # Invalid UTR -> 400
    bad_utr = brand.post(
        f"/v1/orders/{order.id}/payment-claim/",
        {"utr": "ab", "amount": order.brand_total_paise},
        format="json",
    )
    assert bad_utr.status_code == 400
    assert "utr" in bad_utr.json()["error"]["details"]

    # Invalid amount (0 / < ₹1 / decimal string) -> 400
    for bad_amt in (0, -500, 50, "2236.00"):
        bad_resp = brand.post(
            f"/v1/orders/{order.id}/payment-claim/",
            {"utr": "UTR123456789", "amount": bad_amt},
            format="json",
        )
        assert bad_resp.status_code == 400
        assert "amount" in bad_resp.json()["error"]["details"]

    # Funded order cannot receive payment claim -> 409
    funded = _create_order(brand.user, creator.user, status=OrderStatus.FUNDED)
    conflict = brand.post(
        f"/v1/orders/{funded.id}/payment-claim/",
        {"utr": "UTR123456789", "amount": funded.brand_total_paise},
        format="json",
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "INVALID_STATUS"


def test_end_to_end_manual_upi_payment_and_payout_flow(brand: APIClient, creator: APIClient) -> None:
    cr_profile = creator.user.creator
    cr_profile.upi_id = "creator.upi@okhdfcbank"
    cr_profile.save(update_fields=["upi_id"])

    order = _create_order(brand.user, creator.user, status=OrderStatus.AWAITING_PAYMENT)

    # 1. Brand submits payment claim with {utr, amount}
    claim_resp = brand.post(
        f"/v1/orders/{order.id}/payment-claim/",
        {"utr": "  utr412345678901  ", "amount": order.brand_total_paise},
        format="json",
    )
    assert claim_resp.status_code == 201, claim_resp.json()
    claim_data = claim_resp.json()["data"]
    assert claim_data["utr"] == "UTR412345678901"
    assert claim_data["orderStatus"] == OrderStatus.AWAITING_PAYMENT
    assert claim_data["amount"]["amount"] == order.brand_total_paise
    assert claim_data["ticket"]["topic"] == TicketTopic.PAYMENTS
    assert "UTR412345678901" in claim_data["ticket"]["subject"]

    order.refresh_from_db()
    assert order.status == OrderStatus.AWAITING_PAYMENT
    ticket = SupportTicket.objects.get(pk=claim_data["ticket"]["id"])
    assert ticket.topic == TicketTopic.PAYMENTS
    assert ticket.order_id == order.id
    assert "UTR412345678901" in ticket.subject
    assert "UTR412345678901" in ticket.messages.first().text

    # 2. Admin marks order paid with {amount, utr} -> funded, opens chat, notifies both parties
    fin_client, _ = _make_admin(AdminRole.FINANCE)
    bad_mark_paid = fin_client.post(
        f"/v1/admin/finance/orders/{order.id}/mark-paid/",
        {"amount": "2236.00", "utr": "  "},
        format="json",
    )
    assert bad_mark_paid.status_code == 400

    mark_paid_resp = fin_client.post(
        f"/v1/admin/finance/orders/{order.id}/mark-paid/",
        {"amount": f"{order.brand_total_paise / 100:.2f}", "utr": "utr412345678901"},
        format="json",
    )
    assert mark_paid_resp.status_code == 200, mark_paid_resp.json()
    mp_data = mark_paid_resp.json()["data"]
    assert mp_data["order"]["status"] == OrderStatus.FUNDED
    assert mp_data["order"]["statusLabel"] == "In escrow"
    assert mp_data["receipt"]["paymentId"] == "UTR412345678901"
    assert mp_data["receipt"]["amount"]["amount"] == order.brand_total_paise
    assert PaymentReceipt.objects.filter(order=order, gateway_payment_id="UTR412345678901").exists()

    convo = Conversation.objects.get(brand=order.brand, creator=order.creator)
    chat_resp = brand.post(f"/v1/conversations/{convo.id}/messages/", {"text": "Payment confirmed!"}, format="json")
    assert chat_resp.status_code == 201
    assert Notification.objects.filter(user=brand.user, type="order_funded").exists()
    assert Notification.objects.filter(user=creator.user, type="order_funded").exists()

    # 3. Creator submits deliverable; Brand approves -> approved, payout pending (NOT auto-paid/sent)
    submit_resp = creator.post(
        f"/v1/orders/{order.id}/deliverables/",
        {"contentUrl": "https://example.com/final-reel", "note": "Ready for review"},
        format="json",
    )
    assert submit_resp.status_code == 201

    approve_resp = brand.post(f"/v1/orders/{order.id}/approve/", {}, format="json")
    assert approve_resp.status_code == 200, approve_resp.json()
    app_data = approve_resp.json()["data"]
    assert app_data["status"] == OrderStatus.APPROVED
    assert app_data["statusLabel"] == "approved, payout pending"

    order.refresh_from_db()
    assert order.status == OrderStatus.APPROVED
    assert order.completed_at is None
    assert order.released_at is None

    payout = WithdrawalRequest.objects.get(creator=cr_profile, payout_details__orderId=str(order.id))
    assert payout.status == "pending"
    assert payout.processed_at is None
    assert payout.amount_paise == order.creator_payout_paise

    # Creator payout views & admin payout list show creator's UPI ID while pending
    creator_payouts = creator.get("/v1/creators/me/payouts/")
    assert creator_payouts.status_code == 200
    assert creator_payouts.json()["data"][0]["upiId"] == "creator.upi@okhdfcbank"
    assert creator_payouts.json()["data"][0]["status"] == "pending"

    creator_withdrawals = creator.get("/v1/creators/me/withdrawals/")
    assert creator_withdrawals.status_code == 200
    assert creator_withdrawals.json()["data"][0]["upiId"] == "creator.upi@okhdfcbank"

    wallet_resp = creator.get("/v1/payouts/")
    assert wallet_resp.status_code == 200
    assert wallet_resp.json()["data"]["upiId"] == "creator.upi@okhdfcbank"
    assert wallet_resp.json()["data"]["payouts"][0]["upiId"] == "creator.upi@okhdfcbank"

    # 4. Admin marks payout sent with {utr} -> status="released", records UTR, notifies creator, completes order
    bad_sent = fin_client.post(
        f"/v1/admin/finance/payouts/{payout.id}/mark-sent/",
        {"utr": "12"},
        format="json",
    )
    assert bad_sent.status_code == 400

    sent_resp = fin_client.post(
        f"/v1/admin/finance/payouts/{payout.id}/mark-sent/",
        {"utr": "  utrpayout998877  "},
        format="json",
    )
    assert sent_resp.status_code == 200, sent_resp.json()
    sdata = sent_resp.json()["data"]["payout"]
    assert sdata["status"] == "released"
    assert sdata["utr"] == "UTRPAYOUT998877"
    assert sdata["reference"] == "UTRPAYOUT998877"
    assert sdata["upiId"] == "creator.upi@okhdfcbank"
    assert sdata["processedAt"] is not None

    order.refresh_from_db()
    assert order.status == OrderStatus.COMPLETED

    assert Notification.objects.filter(
        user=creator.user,
        type="payout_sent",
        data__utr="UTRPAYOUT998877",
    ).exists()

    # Creator payout view & admin released filter & finance summary reflect released payout + UPI ID
    released_list = fin_client.get("/v1/admin/finance/payouts/?status=released")
    assert released_list.status_code == 200
    assert any(p["id"] == str(payout.id) and p["utr"] == "UTRPAYOUT998877" for p in released_list.json()["data"])

    creator_after = creator.get("/v1/creators/me/payouts/")
    assert creator_after.status_code == 200
    assert creator_after.json()["data"][0]["status"] == "released"
    assert creator_after.json()["data"][0]["utr"] == "UTRPAYOUT998877"
    assert creator_after.json()["data"][0]["upiId"] == "creator.upi@okhdfcbank"

    summary = fin_client.get("/v1/admin/finance/summary/")
    assert summary.status_code == 200
    assert summary.json()["data"]["payoutsProcessedPaise"] >= order.creator_payout_paise
