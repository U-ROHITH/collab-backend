import uuid
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.creators.models import ApprovalStatus
from apps.identity.models import AdminRole, AuditLog, Role, User, UserStatus
from apps.identity.services import issue_admin_tokens, issue_tokens
from apps.money.models import CreatorWallet, WithdrawalRequest
from apps.orders import services as order_services
from apps.orders.models import Order, OrderStatus
from tests.fixtures import USAGE_RIGHTS

pytestmark = pytest.mark.django_db


def _make_admin_client(role: str = AdminRole.SUPER_ADMIN) -> tuple[APIClient, User]:
    admin = User.objects.create_user(
        email=f"sa_{role}_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=role,
        is_staff=True,
    )
    client = APIClient()
    tokens = issue_admin_tokens(admin)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.access}")
    return client, admin


def test_delete_user_requires_super_admin(make_creator: Any, make_brand: Any) -> None:
    target = make_creator("Target Creator", kyc=False)
    url = f"/v1/admin/users/{target.user.id}/"

    anon = APIClient()
    assert anon.delete(url, {"reason": "test"}, format="json").status_code == 401

    assert target.delete(url, {"reason": "self"}, format="json").status_code == 403

    brand = make_brand("Non-Admin Brand")
    assert brand.delete(url, {"reason": "brand"}, format="json").status_code == 403

    ts_client, _ = _make_admin_client(AdminRole.TRUST_SAFETY)
    assert ts_client.delete(url, {"reason": "trust_safety"}, format="json").status_code == 403

    fin_client, _ = _make_admin_client(AdminRole.FINANCE)
    assert fin_client.delete(url, {"reason": "finance"}, format="json").status_code == 403

    # Non-aal2 super_admin token must be rejected
    sa_no_mfa_user = User.objects.create_user(
        email=f"sa_no_mfa_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=AdminRole.SUPER_ADMIN,
        is_staff=True,
    )
    no_mfa_client = APIClient()
    no_mfa_tokens = issue_tokens(sa_no_mfa_user)
    no_mfa_client.credentials(HTTP_AUTHORIZATION=f"Bearer {no_mfa_tokens.access}")
    assert no_mfa_client.delete(url, {"reason": "no_mfa"}, format="json").status_code == 403

    assert User.objects.filter(pk=target.user.id).exists()


def test_delete_user_requires_non_empty_reason(make_creator: Any) -> None:
    target = make_creator("Missing Reason Creator", kyc=False)
    sa_client, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    url = f"/v1/admin/users/{target.user.id}/"

    assert sa_client.delete(url).status_code == 400
    assert sa_client.delete(url, {"reason": ""}, format="json").status_code == 400
    assert sa_client.delete(url, {"reason": "   "}, format="json").status_code == 400
    assert User.objects.filter(pk=target.user.id).exists()
    assert not AuditLog.objects.filter(action="account.deleted", entity_id=str(target.user.id)).exists()


@pytest.mark.parametrize(
    "blocking_status",
    [
        OrderStatus.AWAITING_PAYMENT,
        OrderStatus.FUNDED,
        OrderStatus.DRAFT_SUBMITTED,
        OrderStatus.REVISION_REQUESTED,
        OrderStatus.APPROVED,
        OrderStatus.DISPUTED,
    ],
)
def test_delete_user_blocked_by_open_orders(make_brand: Any, make_creator: Any, blocking_status: str) -> None:
    brand = make_brand("Blocking Brand")
    creator = make_creator("Blocking Creator")
    sa_client, _ = _make_admin_client(AdminRole.SUPER_ADMIN)

    order = order_services.create_order(
        actor=brand.user,
        brand=brand.user.brand,
        creator=creator.user.creator,
        source_type="offer",
        source_id=uuid.uuid4(),
        title="Open Escrow Deal",
        deliverables="1 Reel",
        brief="Brief",
        subtotal_paise=250_000,
        delivery_days=5,
        usage_rights=USAGE_RIGHTS,
    )
    if blocking_status != OrderStatus.AWAITING_PAYMENT:
        Order.objects.filter(pk=order.pk).update(status=blocking_status)

    for uid in (creator.user.id, brand.user.id):
        resp = sa_client.delete(f"/v1/admin/users/{uid}/", {"reason": "Cleanup"}, format="json")
        assert resp.status_code == 409, resp.json()
        body = resp.json()
        assert body["error"]["code"] == "OPEN_OBLIGATIONS_EXIST"
        assert "open order" in body["error"]["message"].lower()
        assert User.objects.filter(pk=uid, status=UserStatus.ACTIVE).exists()
        assert not AuditLog.objects.filter(action="account.deleted", entity_id=str(uid)).exists()


def test_delete_user_blocked_by_pending_payout(make_creator: Any) -> None:
    creator = make_creator("Payout Creator")
    sa_client, _ = _make_admin_client(AdminRole.SUPER_ADMIN)

    wallet, _ = CreatorWallet.objects.get_or_create(creator=creator.user.creator)
    WithdrawalRequest.objects.create(
        creator=creator.user.creator,
        wallet=wallet,
        amount_paise=150_000,
        payout_method="upi",
        payout_details={"upiId": "creator@upi"},
        status="pending",
    )

    resp = sa_client.delete(
        f"/v1/admin/users/{creator.user.id}/",
        {"reason": "User requested deletion"},
        format="json",
    )
    assert resp.status_code == 409, resp.json()
    assert resp.json()["error"]["code"] == "OPEN_OBLIGATIONS_EXIST"
    assert "pending payout" in resp.json()["error"]["message"].lower()
    assert User.objects.filter(pk=creator.user.id, status=UserStatus.ACTIVE).exists()
    assert not AuditLog.objects.filter(action="account.deleted", entity_id=str(creator.user.id)).exists()


def test_delete_user_success_idempotent_revokes_tokens_and_hides_account(make_creator: Any) -> None:
    target = make_creator("Delete Me Creator", kyc=False)
    target.user.creator.approval_status = ApprovalStatus.APPROVED
    target.user.creator.save(update_fields=["approval_status"])
    sa_client, sa_user = _make_admin_client(AdminRole.SUPER_ADMIN)

    target_tokens = issue_tokens(target.user)
    target_authed = APIClient()
    target_authed.credentials(HTTP_AUTHORIZATION=f"Bearer {target_tokens.access}")
    assert target_authed.get("/v1/auth/me/").status_code == 200

    # Account visible in admin creators list before deletion
    before_list = sa_client.get("/v1/admin/users/creators/?q=Delete Me Creator")
    assert before_list.status_code == 200
    assert any(item["id"] == str(target.user.creator.id) for item in before_list.json()["data"])

    creator_id = str(target.user.creator.id)
    url = f"/v1/admin/users/{target.user.id}/"
    resp = sa_client.delete(
        url,
        {"reason": "Spam account removal"},
        format="json",
        HTTP_IDEMPOTENCY_KEY="del-key-001",
    )
    assert resp.status_code == 204
    assert "X-Server-Time-Ms" in resp
    assert float(resp["X-Server-Time-Ms"]) >= 0.0

    # User removed from DB & admin list & creator detail & public discovery
    assert not User.objects.filter(pk=target.user.id).exists()
    after_list = sa_client.get("/v1/admin/users/creators/?q=Delete Me Creator")
    assert after_list.status_code == 200
    assert after_list.json()["data"] == []
    assert sa_client.get(f"/v1/admin/users/creators/{creator_id}/").status_code == 404

    # Old access and refresh tokens rejected immediately
    assert target_authed.get("/v1/auth/me/").status_code == 401
    refresh_resp = APIClient().post("/v1/auth/token/refresh/", {"refresh": target_tokens.refresh}, format="json")
    assert refresh_resp.status_code in (401, 403)

    # Strictly 1 AuditLog row with admin, target userId, reason, and deletedAt
    logs = AuditLog.objects.filter(action="account.deleted", entity_id=str(target.user.id))
    assert logs.count() == 1
    log = logs.first()
    assert log is not None
    assert log.actor_id == sa_user.id
    assert log.metadata["reason"] == "Spam account removal"
    assert log.metadata["userId"] == str(target.user.id)
    assert "deletedAt" in log.metadata

    # Retries succeed idempotently with 204 and NO duplicate AuditLog rows
    retry1 = sa_client.delete(
        url,
        {"reason": "Spam account removal"},
        format="json",
        HTTP_IDEMPOTENCY_KEY="del-key-001",
    )
    retry2 = sa_client.delete(f"{url}?reason=Retry%20cleanup")
    assert retry1.status_code == 204
    assert retry2.status_code == 204
    assert AuditLog.objects.filter(action="account.deleted", entity_id=str(target.user.id)).count() == 1


def test_delete_user_with_completed_order_anonymises_hides_and_supports_query_or_header_reason(
    make_brand: Any, make_creator: Any
) -> None:
    brand = make_brand("Completed Order Brand")
    creator = make_creator("Completed Order Creator")
    sa_client, sa_user = _make_admin_client(AdminRole.SUPER_ADMIN)

    order = order_services.create_order(
        actor=brand.user,
        brand=brand.user.brand,
        creator=creator.user.creator,
        source_type="offer",
        source_id=uuid.uuid4(),
        title="Finished Order",
        deliverables="1 Story",
        brief="Done",
        subtotal_paise=150_000,
        delivery_days=3,
        usage_rights=USAGE_RIGHTS,
    )
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.COMPLETED)

    creator_tokens = issue_tokens(creator.user)
    creator_authed = APIClient()
    creator_authed.credentials(HTTP_AUTHORIZATION=f"Bearer {creator_tokens.access}")

    creator_id = str(creator.user.creator.id)
    # Visible before deletion
    before_list = sa_client.get("/v1/admin/users/creators/?q=Completed Order Creator")
    assert any(row["id"] == creator_id for row in before_list.json()["data"])

    resp = sa_client.delete(
        f"/v1/admin/users/{creator.user.id}/",
        HTTP_X_REASON="Creator offboarded cleanly",
    )
    assert resp.status_code == 204
    assert "X-Server-Time-Ms" in resp

    creator.user.refresh_from_db()
    assert creator.user.status == UserStatus.DEACTIVATED

    # Excluded from default admin creator list and public creator detail
    assert sa_client.get("/v1/admin/users/creators/?q=Completed Order Creator").json()["data"] == []
    assert sa_client.get("/v1/admin/users/creators/").json()["meta"]["total"] >= 0
    ids_in_list = {row["id"] for row in sa_client.get("/v1/admin/users/creators/").json()["data"]}
    assert creator_id not in ids_in_list
    assert APIClient().get(f"/v1/creators/{creator_id}/").status_code == 404

    # Old credentials immediately rejected
    assert creator_authed.get("/v1/auth/me/").status_code in (401, 403)
    refresh_resp = APIClient().post(
        "/v1/auth/token/refresh/",
        {"refresh": creator_tokens.refresh},
        format="json",
    )
    assert refresh_resp.status_code in (401, 403)

    # AuditLog has 1 entry; retry stays idempotent with 1 entry
    assert AuditLog.objects.filter(action="account.deleted", entity_id=str(creator.user.id)).count() == 1
    retry = sa_client.delete(f"/v1/admin/users/{creator.user.id}/?reason=Duplicate%20click")
    assert retry.status_code == 204
    logs = AuditLog.objects.filter(action="account.deleted", entity_id=str(creator.user.id))
    assert logs.count() == 1
    assert logs.first().actor_id == sa_user.id  # type: ignore[union-attr]
