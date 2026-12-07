import uuid
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.brands.models import Brand, BrandHiddenCreator
from apps.creators.models import Creator, CreatorPackage
from apps.identity.models import AdminRole, AuditLog, Role, User, UserStatus
from apps.identity.services import issue_admin_tokens, issue_tokens
from apps.money.models import CreatorWallet, WithdrawalRequest
from apps.orders import services as order_services
from apps.orders.models import Order, OrderStatus
from tests.fixtures import USAGE_RIGHTS

pytestmark = pytest.mark.django_db


def test_self_delete_requires_auth(anon: APIClient) -> None:
    assert anon.delete("/v1/auth/me/").status_code == 401


def test_self_delete_blocks_admin_account() -> None:
    admin = User.objects.create_user(
        email=f"sa_selfdel_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=AdminRole.SUPER_ADMIN,
        is_staff=True,
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(admin).access}")
    res = client.delete("/v1/auth/me/", {"reason": "leaving"}, format="json")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "ADMIN_ACCOUNT_PROTECTED"


def test_self_delete_clean_creator_erases_and_revokes_tokens(
    make_creator: Any,
    make_brand: Any,
) -> None:
    brand_client = make_brand("HideBrand")
    creator_client = make_creator("Leaving Creator", kyc=False)
    uid = creator_client.user.id
    cid = creator_client.user.creator.id
    brand_client.post(f"/v1/brands/me/hidden-creators/{cid}/")
    assert BrandHiddenCreator.objects.filter(creator_id=cid).exists()

    refresh_token = issue_tokens(creator_client.user).refresh
    res = creator_client.delete("/v1/auth/me/", {"reason": "No longer needed"}, format="json")
    assert res.status_code == 204

    assert not User.objects.filter(pk=uid).exists()
    assert not Creator.objects.filter(pk=cid).exists()
    assert not BrandHiddenCreator.objects.filter(creator_id=cid).exists()

    audit = AuditLog.objects.get(action="account.self_deleted", entity_id=str(uid))
    assert audit.metadata["outcome"] == "deleted"
    assert audit.metadata["reason"] == "No longer needed"

    # Existing JWT & refresh token must no longer authenticate
    assert creator_client.get("/v1/auth/me/").status_code == 401
    assert creator_client.post("/v1/auth/token/refresh/", {"refresh": refresh_token}, format="json").status_code == 401


def test_self_delete_blocked_by_open_order_or_pending_payout(
    make_brand: Any,
    make_creator: Any,
) -> None:
    brand_client = make_brand("OrderBrand")
    creator_client = make_creator("BusyCreator")
    pkg = CreatorPackage.objects.create(
        creator=creator_client.user.creator,
        title="1 Reel",
        platform="instagram",
        deliverables="1 Reel",
        price_paise=500_000,
        delivery_days=3,
    )
    order = order_services.create_order(
        actor=brand_client.user,
        brand=brand_client.user.brand,
        creator=creator_client.user.creator,
        source_type="offer",
        source_id=uuid.uuid4(),
        title="1 Reel",
        deliverables="1 Reel",
        brief="Brief",
        usage_rights=USAGE_RIGHTS,
        subtotal_paise=pkg.price_paise,
        delivery_days=pkg.delivery_days,
    )

    for client in (creator_client, brand_client):
        res = client.delete("/v1/auth/me/")
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "OPEN_OBLIGATIONS_EXIST"

    # Settle order to completed, then test pending payout blocks creator deletion
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.COMPLETED)
    wallet, _ = CreatorWallet.objects.get_or_create(creator=creator_client.user.creator)
    payout = WithdrawalRequest.objects.create(
        wallet=wallet,
        creator=creator_client.user.creator,
        amount_paise=order.creator_payout_paise,
        payout_method="upi",
        payout_details={"upiId": "busy@upi"},
        status="pending",
    )
    res_payout = creator_client.delete("/v1/auth/me/")
    assert res_payout.status_code == 409
    assert res_payout.json()["error"]["code"] == "OPEN_OBLIGATIONS_EXIST"

    # Once payout is paid, brand and creator can self-delete -> anonymised to preserve financial records
    WithdrawalRequest.objects.filter(pk=payout.pk).update(status="paid")
    del_brand = brand_client.delete("/v1/auth/me/", {"reason": "Closing brand"}, format="json")
    assert del_brand.status_code == 204
    brand_user = User.objects.get(pk=brand_client.user.id)
    assert brand_user.status == UserStatus.DEACTIVATED
    assert brand_user.email.endswith("@anonymised.local")
    b = Brand.objects.get(owner=brand_user)
    assert b.location == ""
    assert b.contact_role == ""
    assert Order.objects.filter(pk=order.pk).exists()
    assert brand_client.get("/v1/auth/me/").status_code in (401, 403)
