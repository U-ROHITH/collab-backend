import uuid
from typing import Any

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.campaigns.models import Bid, BidStatus, Campaign, ModerationStatus
from apps.creators.models import Category, Creator
from apps.identity.models import AdminRole, Role, User
from apps.identity.services import issue_admin_tokens
from apps.kyc.models import KycProfile, KycStatus
from apps.moderation.models import (
    BidAlert,
    BidAlertSeverity,
    BidAlertStatus,
    BidAlertType,
)
from apps.notifications.models import Notification
from apps.orders.models import Order, OrderStatus, Review, ReviewStatus, SourceType

pytestmark = pytest.mark.django_db


def _make_admin_client(role: str = AdminRole.TRUST_SAFETY) -> tuple[APIClient, User]:
    admin = User.objects.create_user(
        email=f"admin_{role}_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=role,
        is_staff=True,
    )
    client = APIClient()
    tokens = issue_admin_tokens(admin)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.access}")
    client.user = admin  # type: ignore[attr-defined]
    return client, admin


# --- 1. Account Suspension & Session Revocation -------------------------------------


def test_suspend_account_blocks_user_and_revokes_sessions(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator_user = creator.user  # type: ignore[attr-defined]
    creator_obj = creator_user.creator
    creator_obj.featured = True
    creator_obj.featured_order = 1
    creator_obj.save()

    # 1. Suspend creator account
    suspend_resp = admin_client.post(
        f"/v1/admin/users/{creator_user.id}/suspend/",
        {"reason": "Terms of service violation"},
        format="json",
    )
    assert suspend_resp.status_code == 200
    res_data = suspend_resp.json()["data"]
    assert res_data["user"]["status"] == "suspended"
    assert res_data["audit"]["id"]
    assert res_data["audit"]["hash"]

    # Check creator side effect: featured is cleared
    creator_obj.refresh_from_db()
    assert creator_obj.featured is False
    assert creator_obj.featured_order == 0

    # Notification sent to user
    notif = Notification.objects.filter(user=creator_user, type="account_suspended").first()
    assert notif is not None

    # 2. Signed-in calls with existing token now receive 403 ACCOUNT_SUSPENDED
    me_resp = creator.get("/v1/creators/me/")
    assert me_resp.status_code == 403
    assert me_resp.json()["error"]["code"] == "ACCOUNT_SUSPENDED"

    # Cannot suspend already suspended user -> 409
    dup_resp = admin_client.post(
        f"/v1/admin/users/{creator_user.id}/suspend/",
        {"reason": "Again"},
        format="json",
    )
    assert dup_resp.status_code == 409
    assert dup_resp.json()["error"]["code"] == "ALREADY_SUSPENDED"

    # 3. Reactivate account
    react_resp = admin_client.post(
        f"/v1/admin/users/{creator_user.id}/reactivate/",
        {"reason": "Appeal accepted"},
        format="json",
    )
    assert react_resp.status_code == 200
    assert react_resp.json()["data"]["user"]["status"] == "active"

    # Cannot reactivate active user -> 409
    dup_react = admin_client.post(f"/v1/admin/users/{creator_user.id}/reactivate/", format="json")
    assert dup_react.status_code == 409
    assert dup_react.json()["error"]["code"] == "ALREADY_ACTIVE"

    # 4. Suspend via profile ID and via /v1/admin/users/accounts/... alias
    profile_suspend_resp = admin_client.post(
        f"/v1/admin/users/accounts/{creator_obj.id}/suspend/",
        {"reason": "Profile ID test"},
        format="json",
    )
    assert profile_suspend_resp.status_code == 200
    assert profile_suspend_resp.json()["data"]["user"]["id"] == str(creator_user.id)
    assert profile_suspend_resp.json()["data"]["user"]["status"] == "suspended"

    # Reactivate via profile ID and accounts alias
    profile_react_resp = admin_client.post(
        f"/v1/admin/users/accounts/{creator_obj.id}/reactivate/",
        {"reason": "Reactivate profile ID test"},
        format="json",
    )
    assert profile_react_resp.status_code == 200
    assert profile_react_resp.json()["data"]["user"]["status"] == "active"


def test_suspend_brand_hides_live_campaigns(brand: APIClient, campaign_payload: dict[str, Any]) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    brand_user = brand.user  # type: ignore[attr-defined]

    # Create live campaign with a pending bid
    c = brand.post("/v1/campaigns/", campaign_payload, format="json").json()["data"]
    camp = Campaign.objects.get(pk=c["id"])
    camp.moderation_status = ModerationStatus.LIVE
    camp.save()

    creator_user = User.objects.create_user(phone="+919876543210")
    cr = Creator.objects.create(user=creator_user, slug="bidder-c", display_name="Bidder")
    bid = Bid.objects.create(campaign=camp, creator=cr, price_paise=500_000, message="Hi", delivery_days=3)

    # Suspend brand
    suspend_resp = admin_client.post(
        f"/v1/admin/users/{brand_user.id}/suspend/",
        {"reason": "Payment fraud suspected"},
        format="json",
    )
    assert suspend_resp.status_code == 200

    # Campaign is now hidden and bid is held
    camp.refresh_from_db()
    assert camp.moderation_status == ModerationStatus.HIDDEN
    bid.refresh_from_db()
    assert bid.status == BidStatus.HELD


def test_password_reset_and_sessions(brand: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    user = brand.user  # type: ignore[attr-defined]

    # 1. Password reset flow
    pr_resp = admin_client.post(f"/v1/admin/users/{user.id}/password-reset/")
    assert pr_resp.status_code == 200
    assert pr_resp.json()["data"]["expiresInMinutes"] == 30
    assert pr_resp.json()["data"]["audit"]["id"]

    # 2. List sessions
    sess_resp = admin_client.get(f"/v1/admin/users/{user.id}/sessions/")
    assert sess_resp.status_code == 200
    sessions = sess_resp.json()["data"]
    assert len(sessions) >= 1

    # 3. Revoke sessions
    revoke_resp = admin_client.post(f"/v1/admin/users/{user.id}/sessions/revoke/")
    assert revoke_resp.status_code == 200
    assert revoke_resp.json()["data"]["revokedCount"] >= 1

    # Sessions list is now empty
    sess_after = admin_client.get(f"/v1/admin/users/{user.id}/sessions/").json()["data"]
    assert len(sess_after) == 0


# --- 2. Admin Creator Search, Detail & Curation ------------------------------------


def test_admin_creators_list_and_curate(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    user = creator.user  # type: ignore[attr-defined]
    cr = user.creator

    # List creators
    list_resp = admin_client.get("/v1/admin/users/creators/")
    assert list_resp.status_code == 200
    res = list_resp.json()
    assert res["meta"]["total"] >= 1
    assert any(c["id"] == str(cr.id) and c["userId"] == str(user.id) for c in res["data"])

    # Detail
    detail_resp = admin_client.get(f"/v1/admin/users/creators/{cr.id}/")
    assert detail_resp.status_code == 200
    data = detail_resp.json()["data"]
    assert data["userId"] == str(user.id)
    assert data["displayName"] == cr.display_name
    assert "metrics" in data
    assert "recentOrders" in data

    # Create category for tags
    Category.objects.create(name="Beauty", slug="beauty")

    # Curate creator: badges, tags, featured
    # Verified Pro requires verified KYC (which test creator has via conftest)
    curate_resp = admin_client.patch(
        f"/v1/admin/users/creators/{cr.id}/",
        {
            "badges": ["Verified Pro", "Top rated"],
            "tags": ["Beauty"],
            "featured": True,
        },
        format="json",
    )
    assert curate_resp.status_code == 200
    curated = curate_resp.json()["data"]["creator"]
    assert "Verified Pro" in curated["badges"]
    assert "Top rated" in curated["badges"]
    assert curated["tags"] == ["Beauty"]
    assert curated["featured"] is True
    assert curated["featuredOrder"] >= 1


def test_verified_pro_badge_requires_kyc(brand: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    # Creator with unverified KYC
    user = User.objects.create_user(phone="+919876599999")
    cr = Creator.objects.create(user=user, slug="unverified-c", display_name="Unverified")
    KycProfile.objects.update_or_create(user=user, defaults={"status": KycStatus.NOT_STARTED})

    resp = admin_client.patch(
        f"/v1/admin/users/creators/{cr.id}/",
        {"badges": ["Verified Pro"]},
        format="json",
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "KYC_REQUIRED"


# --- 3. Categories & Featured Ordering ----------------------------------------------


def test_categories_crud_and_merge(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    cr = creator.user.creator  # type: ignore[attr-defined]

    # Create Category
    c1_resp = admin_client.post(
        "/v1/admin/users/categories/",
        {"name": "Gaming", "description": "Esports and streaming"},
        format="json",
    )
    assert c1_resp.status_code == 201
    c1 = c1_resp.json()["data"]

    c2_resp = admin_client.post(
        "/v1/admin/users/categories/",
        {"name": "Video Games", "description": "Console and PC"},
        format="json",
    )
    assert c2_resp.status_code == 201
    c2 = c2_resp.json()["data"]

    # Assign c1 to creator
    cr.categories = ["Gaming"]
    cr.tags = ["Gaming"]
    cr.save()

    # Merge Gaming into Video Games
    merge_resp = admin_client.post(
        f"/v1/admin/users/categories/{c1['id']}/merge/",
        {"targetCategoryId": c2["id"]},
        format="json",
    )
    assert merge_resp.status_code == 200
    assert merge_resp.json()["data"]["name"] == "Video Games"

    # Source category is deleted
    assert not Category.objects.filter(pk=c1["id"]).exists()

    # Creator categories updated
    cr.refresh_from_db()
    assert "Video Games" in cr.categories
    assert "Video Games" in cr.tags


def test_featured_creators_order(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    cr = creator.user.creator  # type: ignore[attr-defined]

    # List featured creators
    f_resp = admin_client.get("/v1/admin/users/featured-creators/")
    assert f_resp.status_code == 200
    assert "featured" in f_resp.json()["data"]
    assert "eligible" in f_resp.json()["data"]

    # Set featured order
    ord_resp = admin_client.put(
        "/v1/admin/users/featured-creators/order/",
        {"creatorIds": [str(cr.id)]},
        format="json",
    )
    assert ord_resp.status_code == 200
    ordered = ord_resp.json()["data"]
    assert len(ordered) == 1
    assert ordered[0]["id"] == str(cr.id)
    assert ordered[0]["featured"] is True
    assert ordered[0]["featuredOrder"] == 1


# --- 4. Reviews Moderation ---------------------------------------------------------


def test_review_moderation(brand: APIClient, creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    brand_obj = brand.user.brand  # type: ignore[attr-defined]
    creator_obj = creator.user.creator  # type: ignore[attr-defined]

    order = Order.objects.create(
        brand=brand_obj,
        creator=creator_obj,
        source_type=SourceType.BID,
        source_id=uuid.uuid4(),
        title="Test Order",
        brief="Brief",
        deliverables="Reel",
        delivery_days=7,
        fee_config_snapshot={},
        subtotal_paise=100_000,
        platform_fee_paise=0,
        gst_paise=0,
        tds_paise=0,
        creator_payout_paise=100_000,
        brand_total_paise=100_000,
        status=OrderStatus.COMPLETED,
    )

    review = Review.objects.create(
        order=order,
        brand=brand_obj,
        creator=creator_obj,
        stars=5,
        text="Great work!",
        status=ReviewStatus.VISIBLE,
    )
    creator_obj.rating_sum = 5
    creator_obj.rating_count = 1
    creator_obj.save()

    # 1. Admin review list
    r_list = admin_client.get("/v1/admin/moderation/reviews/")
    assert r_list.status_code == 200
    assert any(r["id"] == str(review.id) for r in r_list.json()["data"])
    assert r_list.json()["meta"]["counts"]["visible"] >= 1

    # 2. Admin delete review
    del_resp = admin_client.post(
        f"/v1/admin/moderation/reviews/{review.id}/delete/",
        {"reason": "Spam or irrelevant text"},
        format="json",
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["data"]["review"]["status"] == "removed"

    # Rating recalculated
    creator_obj.refresh_from_db()
    assert creator_obj.rating_count == 0
    assert creator_obj.rating_sum == 0

    # 3. Admin keep review
    keep_resp = admin_client.post(
        f"/v1/admin/moderation/reviews/{review.id}/keep/",
        {"note": "Legitimate verified review"},
        format="json",
    )
    assert keep_resp.status_code == 200
    assert keep_resp.json()["data"]["review"]["status"] == "visible"

    creator_obj.refresh_from_db()
    assert creator_obj.rating_count == 1
    assert creator_obj.rating_sum == 5


# --- 5. Abuse Reports & Bid Alerts -------------------------------------------------


def test_abuse_report_flow(brand: APIClient, creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator_user = creator.user  # type: ignore[attr-defined]
    cr = creator_user.creator

    # 1. Brand files abuse report against creator
    rep_resp = brand.post(
        "/v1/abuse-reports/",
        {
            "targetType": "creator",
            "targetId": str(cr.id),
            "reason": "Harassment in messages",
            "details": "Sent abusive messages",
        },
        format="json",
    )
    assert rep_resp.status_code == 201
    rep_id = rep_resp.json()["data"]["id"]

    # Duplicate report by same user -> 409
    dup = brand.post(
        "/v1/abuse-reports/",
        {
            "targetType": "creator",
            "targetId": str(cr.id),
            "reason": "Repeat report",
        },
        format="json",
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "ALREADY_REPORTED"

    # 2. Admin lists reports
    admin_list = admin_client.get("/v1/admin/moderation/abuse-reports/")
    assert admin_list.status_code == 200
    assert any(r["id"] == rep_id for r in admin_list.json()["data"])
    assert admin_list.json()["meta"]["counts"]["pending"] >= 1

    # 3. Admin warns target user
    warn_resp = admin_client.post(
        f"/v1/admin/moderation/abuse-reports/{rep_id}/warn/",
        {
            "reason": "Harassment violation",
            "warningMessage": "Please adhere to community guidelines or face suspension.",
        },
        format="json",
    )
    assert warn_resp.status_code == 200
    assert warn_resp.json()["data"]["report"]["actionTaken"] == "user_warned"

    # Target user received warning notification
    notif = Notification.objects.filter(user=creator_user, type="admin_warning").first()
    assert notif is not None


def test_bid_alerts_flow(brand: APIClient, campaign_payload: dict[str, Any]) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    c = brand.post("/v1/campaigns/", campaign_payload, format="json").json()["data"]
    camp = Campaign.objects.get(pk=c["id"])

    # Create 2 creators and bids
    u1 = User.objects.create_user(phone="+919876500001")
    cr1 = Creator.objects.create(user=u1, slug="c-1", display_name="C 1")
    b1 = Bid.objects.create(campaign=camp, creator=cr1, price_paise=10_000, message="Low", delivery_days=2)

    # Create bid alert
    alert = BidAlert.objects.create(
        campaign=camp,
        alert_type=BidAlertType.SUSPICIOUS_LOW_BID,
        severity=BidAlertSeverity.HIGH,
        status=BidAlertStatus.PENDING,
        details={"minBudget": camp.budget_min_paise, "bidPrice": 10_000},
    )
    alert.bids.add(b1)

    # 1. Admin list alerts
    alerts_list = admin_client.get("/v1/admin/moderation/bid-alerts/")
    assert alerts_list.status_code == 200
    assert any(a["id"] == str(alert.id) for a in alerts_list.json()["data"])

    # 2. Freeze bids
    freeze_resp = admin_client.post(f"/v1/admin/moderation/bid-alerts/{alert.id}/freeze-bids/")
    assert freeze_resp.status_code == 200
    assert freeze_resp.json()["data"]["alert"]["status"] == "frozen"

    b1.refresh_from_db()
    assert b1.status == BidStatus.HELD

    # 3. Dismiss alert
    dismiss_resp = admin_client.post(
        f"/v1/admin/moderation/bid-alerts/{alert.id}/dismiss/",
        {"reason": "False positive"},
        format="json",
    )
    assert dismiss_resp.status_code == 200
    assert dismiss_resp.json()["data"]["alert"]["status"] == "dismissed"


def test_admin_notifications_extended_fields(creator: APIClient) -> None:
    admin_client, admin_user = _make_admin_client(role=AdminRole.SUPER_ADMIN)
    notif = Notification.objects.create(
        user=admin_user,
        type="support_reply",
        title="New Support Reply",
        body="Admin replied to your ticket",
        data={"ticketId": "11111111-1111-1111-1111-111111111111", "foo": "bar"},
    )

    resp = admin_client.get("/v1/admin/system/notifications/")
    assert resp.status_code == 200
    items = resp.json()["data"]
    match = next((item for item in items if item["id"] == str(notif.id)), None)
    assert match is not None
    assert match["kind"] == "support"  # bell category (work list item 6); `type` keeps the event
    assert match["type"] == "support_reply"
    assert match["read"] is False
    assert match["isRead"] is False
    assert match["targetType"] == "ticket"
    assert match["targetId"] == "11111111-1111-1111-1111-111111111111"
    assert match["title"] == "New Support Reply"
    assert match["body"] == "Admin replied to your ticket"


def test_admin_creator_and_brand_suspension_object(creator: APIClient, brand: APIClient) -> None:
    admin_client, admin_user = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    cr = creator.user.creator  # type: ignore[attr-defined]
    br = brand.user.brand  # type: ignore[attr-defined]

    # Active creator detail
    cr_resp = admin_client.get(f"/v1/admin/users/creators/{cr.id}/")
    assert cr_resp.status_code == 200
    cr_data = cr_resp.json()["data"]
    assert cr_data["userId"] == str(creator.user.id)  # type: ignore[attr-defined]
    assert cr_data["status"] == "active"
    assert cr_data["suspension"] is None

    # Suspend creator with reason and note
    sus_resp = admin_client.post(
        f"/v1/admin/users/{creator.user.id}/suspend/",  # type: ignore[attr-defined]
        {"reason": "Spam behavior", "note": "Reported by multiple users"},
        format="json",
    )
    assert sus_resp.status_code == 200

    # Suspended creator detail reflects suspension object
    cr_resp2 = admin_client.get(f"/v1/admin/users/creators/{cr.id}/")
    assert cr_resp2.status_code == 200
    cr_data2 = cr_resp2.json()["data"]
    assert cr_data2["status"] == "suspended"
    assert cr_data2["suspension"] is not None
    assert cr_data2["suspension"]["reason"] == "Spam behavior"
    assert cr_data2["suspension"]["by"] == admin_user.email
    assert cr_data2["suspension"]["at"] is not None

    # Suspended creator in list endpoint
    cr_list = admin_client.get("/v1/admin/users/creators/?status=suspended")
    assert cr_list.status_code == 200
    cr_item = next(item for item in cr_list.json()["data"] if item["id"] == str(cr.id))
    assert cr_item["userId"] == str(creator.user.id)  # type: ignore[attr-defined]
    assert cr_item["status"] == "suspended"
    assert cr_item["suspension"]["reason"] == "Spam behavior"

    # Suspend brand
    b_sus = admin_client.post(
        f"/v1/admin/users/{brand.user.id}/suspend/",  # type: ignore[attr-defined]
        {"reason": "Payment dispute", "note": "Chargeback triggered"},
        format="json",
    )
    assert b_sus.status_code == 200

    br_resp = admin_client.get(f"/v1/admin/users/brands/{br.id}/")
    assert br_resp.status_code == 200
    br_data = br_resp.json()["data"]
    assert br_data["userId"] == str(brand.user.id)  # type: ignore[attr-defined]
    assert br_data["status"] == "suspended"
    assert br_data["suspension"] is not None
    assert br_data["suspension"]["reason"] == "Payment dispute"
    assert br_data["suspension"]["by"] == admin_user.email


def test_admin_password_reset_accepts_reason_and_note(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator_user = creator.user  # type: ignore[attr-defined]
    creator_user.email = "creator_reset_test@linkloom.test"
    creator_user.save()

    resp = admin_client.post(
        f"/v1/admin/users/{creator_user.id}/password-reset/",
        {"reason": "Account recovery requested", "note": "Verified phone call"},
        format="json",
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["sentTo"] == "cr•••@linkloom.test"  # masked: the admin never sees the full address
    assert data["expiresInMinutes"] == 30
    assert "expiresAt" in data
    assert data["audit"]["id"]
    assert data["audit"]["hash"]

    from apps.identity.models import AuditLog

    log = AuditLog.objects.filter(entity_id=str(creator_user.id), action="account.password_reset").first()
    assert log is not None
    assert log.detail["reason"] == "Account recovery requested"
    assert log.detail["note"] == "Verified phone call"


@override_settings(CAMPAIGN_MODERATION_ENFORCED=True)
def test_admin_campaign_list_output_status_and_note(brand: APIClient, campaign_payload: dict[str, Any]) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    c_resp = brand.post("/v1/campaigns/", campaign_payload, format="json")
    assert c_resp.status_code == 201
    camp_id = c_resp.json()["data"]["id"]

    # Admin campaign list includes status
    list_resp = admin_client.get("/v1/admin/campaigns/")
    assert list_resp.status_code == 200
    item = next(item for item in list_resp.json()["data"] if item["id"] == camp_id)
    assert "status" in item
    assert item["status"] == "open"

    # Approve campaign
    app_resp = admin_client.post(f"/v1/admin/campaigns/{camp_id}/approve/")
    assert app_resp.status_code == 200

    # Hide campaign with note
    hide_resp = admin_client.post(
        f"/v1/admin/campaigns/{camp_id}/hide/",
        {"reason": "Temporary investigation", "note": "Internal ticket LL-42"},
        format="json",
    )
    assert hide_resp.status_code == 200
    assert hide_resp.json()["data"]["campaign"]["status"] == "open"

    from apps.identity.models import AuditLog

    hide_log = AuditLog.objects.filter(entity_id=camp_id, action="campaign.hide").first()
    assert hide_log is not None
    assert hide_log.detail["note"] == "Internal ticket LL-42"


def test_direct_register_without_otp_and_login_parity() -> None:
    anon = APIClient()

    # Register brand directly without OTP (phone is optional)
    brand_payload = {
        "email": "DirectBrand@Example.com",
        "phone": "98765 43210",
        "password": "StrongPassword!2026",
        "confirmPassword": "StrongPassword!2026",
        "role": "brand",
        "fullName": "Asha Nair",
        "brandName": "Kaveri Foods",
    }
    b_resp = anon.post("/v1/auth/register/", brand_payload, format="json")
    assert b_resp.status_code == 201, b_resp.json()
    b_data = b_resp.json()["data"]
    assert b_data["access"] and b_data["refresh"]
    assert b_data["user"]["email"] == "directbrand@example.com"
    assert b_data["user"]["phone"] == "+919876543210"
    assert b_data["user"]["role"] == "brand"
    assert b_data["user"]["needsOnboarding"] is False
    assert b_data["user"]["hasPassword"] is True
    assert b_data["user"]["profileId"] is not None

    # Register creator directly without OTP
    c_resp = anon.post(
        "/v1/auth/register/",
        {
            "email": "directcreator@example.com",
            "phone": "09876543211",
            "password": "StrongPassword!2026",
            "confirmPassword": "StrongPassword!2026",
            "role": "creator",
            "fullName": "Rohan Verma",
            "displayName": "Rohan Creates",
        },
        format="json",
    )
    assert c_resp.status_code == 201, c_resp.json()
    assert c_resp.json()["data"]["user"]["role"] == "creator"
    assert c_resp.json()["data"]["user"]["phone"] == "+919876543211"
    assert Creator.objects.get(user__email="directcreator@example.com").display_name == "Rohan Creates"

    # Missing phone succeeds (201, phone=None); missing email or invalid phone -> 400 VALIDATION_ERROR
    no_phone = {k: v for k, v in brand_payload.items() if k != "phone"}
    no_phone_resp = anon.post("/v1/auth/register/", {**no_phone, "email": "nophone@example.com"}, format="json")
    assert no_phone_resp.status_code == 201 and no_phone_resp.json()["data"]["user"]["phone"] is None
    no_email = {k: v for k, v in brand_payload.items() if k != "email"}
    no_email_resp = anon.post("/v1/auth/register/", {**no_email, "phone": "9876543219"}, format="json")
    assert no_email_resp.status_code == 400 and "email" in no_email_resp.json()["error"]["details"]
    bad_phone_resp = anon.post(
        "/v1/auth/register/",
        {**brand_payload, "email": "badphone@example.com", "phone": "12345"},
        format="json",
    )
    assert bad_phone_resp.status_code == 400 and "phone" in bad_phone_resp.json()["error"]["details"]

    # Duplicate email or duplicate phone -> 409 USER_EXISTS
    dup_email = anon.post("/v1/auth/register/", {**brand_payload, "phone": "9876543218"}, format="json")
    assert dup_email.status_code == 409 and dup_email.json()["error"]["code"] == "USER_EXISTS"
    dup_phone = anon.post(
        "/v1/auth/register/",
        {**brand_payload, "email": "fresh@example.com", "phone": "+91 98765-43210"},
        format="json",
    )
    assert dup_phone.status_code == 409 and dup_phone.json()["error"]["code"] == "USER_EXISTS"

    # Registered user can log in with either email or phone, and read/update phone on /brands/me/ and /creators/me/
    login_resp = anon.post(
        "/v1/auth/login/",
        {"identifier": "9876543210", "password": "StrongPassword!2026"},
        format="json",
    )
    assert login_resp.status_code == 200, login_resp.json()
    brand_client = APIClient()
    brand_client.credentials(HTTP_AUTHORIZATION=f"Bearer {login_resp.json()['data']['access']}")
    b_me = brand_client.get("/v1/brands/me/").json()["data"]
    assert b_me["email"] == "directbrand@example.com" and b_me["phone"] == "+919876543210"

    # Brand profile update: rejecting duplicate/invalid phone, updating valid phone
    assert brand_client.patch("/v1/brands/me/", {"phone": "+919876543211"}, format="json").status_code == 409
    assert brand_client.patch("/v1/brands/me/", {"phone": "12345"}, format="json").status_code == 422
    b_upd = brand_client.patch("/v1/brands/me/", {"phone": "98765 43299"}, format="json")
    assert b_upd.status_code == 200 and b_upd.json()["data"]["phone"] == "+919876543299"

    # Creator profile read/update (public creator endpoints must NOT leak email/phone)
    creator_client = APIClient()
    creator_client.credentials(HTTP_AUTHORIZATION=f"Bearer {c_resp.json()['data']['access']}")
    c_me = creator_client.get("/v1/creators/me/").json()["data"]
    assert c_me["email"] == "directcreator@example.com" and c_me["phone"] == "+919876543211"
    c_upd = creator_client.patch("/v1/creators/me/", {"phone": "98765 43288"}, format="json")
    assert c_upd.status_code == 200 and c_upd.json()["data"]["phone"] == "+919876543288"
    assert creator_client.patch("/v1/creators/me/", {"phone": "+919876543299"}, format="json").status_code == 409

    Creator.objects.filter(user__email="directcreator@example.com").update(approval_status="approved")
    pub = anon.get("/v1/creators/").json()["data"][0]
    assert "email" not in pub and "phone" not in pub

    # Clearing phone to empty or null is disallowed for all users (email+phone or SMS-only)
    clear_email_user = brand_client.patch("/v1/brands/me/", {"phone": ""}, format="json")
    assert clear_email_user.status_code == 422 and clear_email_user.json()["error"]["code"] == "INVALID_PHONE"
    assert creator_client.patch("/v1/creators/me/", {"phone": None}, format="json").status_code == 422
    assert brand_client.patch("/v1/auth/me/", {"phone": ""}, format="json").status_code == 422

    # SMS-only user (no email) cannot clear phone via profile patch
    sms_user = User.objects.create_user(phone="+919876500111", role=Role.CREATOR)
    Creator.objects.create(user=sms_user, display_name="SMS Creator", slug="sms-creator-test")
    from apps.identity.services import issue_tokens

    sms_client = APIClient()
    sms_client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(sms_user).access}")
    clear_resp = sms_client.patch("/v1/creators/me/", {"phone": ""}, format="json")
    assert clear_resp.status_code == 422 and clear_resp.json()["error"]["code"] == "INVALID_PHONE"


def test_required_phone_on_phoneless_profiles_super_admin_visibility_and_privacy(
    make_brand: Any, make_creator: Any, campaign_payload: dict[str, Any]
) -> None:
    from apps.identity.services import complete_signup, issue_tokens

    sa_client, _ = _make_admin_client(role=AdminRole.SUPER_ADMIN)

    # 1. Google/email-OTP creator without user.phone can complete creator /setup steps without phone,
    # while brands and /auth/me/ enforce phone when missing and setting a valid +91 phone works everywhere
    g_creator_u = User.objects.create_user(email="gcreator@example.com")
    complete_signup(user=g_creator_u, role=Role.CREATOR, full_name="G Creator", display_name="G Creator")
    g_creator_c = APIClient()
    g_creator_c.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(g_creator_u).access}")

    c_step = g_creator_c.patch("/v1/creators/me/", {"bio": "No phone yet", "upiId": "gcreator@ybl"}, format="json")
    assert c_step.status_code == 200 and c_step.json()["data"]["upiId"] == "gcreator@ybl"
    me_miss = g_creator_c.patch("/v1/auth/me/", {"fullName": "Updated"}, format="json")
    assert me_miss.status_code == 400 and "phone" in me_miss.json()["error"]["details"]

    # Providing valid +91 phone unlocks creator profile & /v1/auth/me/
    c_ok = g_creator_c.patch("/v1/creators/me/", {"bio": "Now has phone", "phone": "98765 55444"}, format="json")
    assert c_ok.status_code == 200 and c_ok.json()["data"]["phone"] == "+919876555444"
    assert g_creator_c.get("/v1/auth/me/").json()["data"]["phone"] == "+919876555444"

    g_brand_u = User.objects.create_user(email="gbrand@example.com")
    complete_signup(user=g_brand_u, role=Role.BRAND, full_name="G Brand", brand_name="G Brand Co")
    g_brand_c = APIClient()
    g_brand_c.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(g_brand_u).access}")

    b_miss = g_brand_c.patch("/v1/brands/me/", {"industry": "Tech"}, format="json")
    assert b_miss.status_code == 400 and "phone" in b_miss.json()["error"]["details"]
    b_dup = g_brand_c.patch("/v1/brands/me/", {"industry": "Tech", "phone": "+919876555444"}, format="json")
    assert b_dup.status_code == 409 and b_dup.json()["error"]["code"] == "USER_EXISTS"

    b_ok = g_brand_c.patch("/v1/brands/me/", {"industry": "Tech", "phone": "+919876555333"}, format="json")
    assert b_ok.status_code == 200 and b_ok.json()["data"]["phone"] == "+919876555333"
    me_upd = g_brand_c.patch("/v1/auth/me/", {"phone": "9876555334", "fullName": "G Brand Updated"}, format="json")
    assert me_upd.status_code == 200 and me_upd.json()["data"]["phone"] == "+919876555334"

    # 2. Super Admin creators & brands list/detail both expose phone & email, and brand list searches by phone
    c_list = sa_client.get("/v1/admin/users/creators/?q=9876555444").json()["data"]
    assert len(c_list) == 1 and c_list[0]["phone"] == "+919876555444" and c_list[0]["email"] == "gcreator@example.com"
    c_det = sa_client.get(f"/v1/admin/users/creators/{g_creator_u.creator.id}/").json()["data"]
    assert c_det["phone"] == "+919876555444" and c_det["email"] == "gcreator@example.com"

    b_list = sa_client.get("/v1/admin/users/brands/?q=9876555334").json()["data"]
    assert len(b_list) == 1 and b_list[0]["phone"] == "+919876555334" and b_list[0]["email"] == "gbrand@example.com"
    b_det = sa_client.get(f"/v1/admin/users/brands/{g_brand_u.brand.id}/").json()["data"]
    assert b_det["phone"] == "+919876555334" and b_det["email"] == "gbrand@example.com"

    # 3. Cross-side privacy: brand never sees creator phone; creator never sees brand phone
    brand = make_brand("Private Brand")
    creator = make_creator("Private Creator")
    camp = brand.post("/v1/campaigns/", campaign_payload, format="json").json()["data"]
    bid = creator.post(
        f"/v1/campaigns/{camp['id']}/bids/", {"price": 700_000, "message": "hi", "deliveryDays": 3}, format="json"
    ).json()["data"]
    order = brand.post(f"/v1/campaigns/{camp['id']}/bids/{bid['id']}/select/").json()["data"]

    assert "phone" not in brand.get(f"/v1/creators/{creator.user.creator.id}/").json()["data"]
    assert "phone" not in brand.get(f"/v1/campaigns/{camp['id']}/bids/").json()["data"][0]["creator"]
    assert "phone" not in creator.get(f"/v1/brands/{brand.user.brand.id}/").json()["data"]
    assert "phone" not in creator.get(f"/v1/campaigns/{camp['id']}/").json()["data"]
    assert brand.user.phone not in str(creator.get(f"/v1/orders/{order['id']}/").content)
    assert creator.user.phone not in str(brand.get(f"/v1/orders/{order['id']}/").content)


def test_admin_direct_password_reset_api_and_ops_view(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    target = creator.user  # type: ignore[attr-defined]
    target.email = "reset_me@example.com"
    target.save(update_fields=["email"])

    resp = admin_client.post(
        f"/v1/admin/users/{target.id}/password-reset/",
        {
            "newPassword": "FreshAdminPass!2026",
            "confirmPassword": "FreshAdminPass!2026",
            "reason": "Support ticket #LL-1042",
        },
        format="json",
    )
    assert resp.status_code == 200, resp.json()
    assert resp.json()["data"]["expiresInMinutes"] == 0
    assert resp.json()["data"]["audit"]["id"]

    # User can log in with the new password
    login_resp = APIClient().post(
        "/v1/auth/login/",
        {"identifier": "reset_me@example.com", "password": "FreshAdminPass!2026"},
        format="json",
    )
    assert login_resp.status_code == 200, login_resp.json()

    # Django Admin /ops/ user_change_password view resets password too
    from django.contrib.admin.sites import AdminSite
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.test import RequestFactory

    from apps.identity.admin import UserAdmin

    su = User.objects.create_superuser(email="ops_pw@example.com", password="x" * 20)
    req = RequestFactory().post(
        f"/ops/identity/user/{target.id}/password/",
        {"password1": "OpsChangedPass!2026", "password2": "OpsChangedPass!2026"},
    )
    req.user = su
    req.session = {}  # type: ignore[attr-defined]
    req._messages = FallbackStorage(req)  # type: ignore[attr-defined]
    ua = UserAdmin(User, AdminSite())
    ops_resp = ua.user_change_password(req, str(target.id))
    assert ops_resp.status_code == 302
    target.refresh_from_db()
    assert target.check_password("OpsChangedPass!2026")


def test_admin_delete_and_anonymise_account_for_support_tickets(make_brand: Any, make_creator: Any) -> None:
    from apps.orders import services as order_services
    from apps.orders.models import Order
    from apps.support.models import SupportTicket, TicketStatus, TicketTopic
    from tests.fixtures import USAGE_RIGHTS

    admin_client, _ = _make_admin_client(role=AdminRole.SUPER_ADMIN)
    ts_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    # 1. Account without orders/payments (even with an "account" support ticket) is deleted completely
    #    (super admin only: Trust & Safety get 403 and use /anonymise/ instead)
    fresh_creator = make_creator("Delete Candidate", kyc=False)
    SupportTicket.objects.create(
        user=fresh_creator.user,
        role="creator",
        topic=TicketTopic.ACCOUNT,
        subject="Please delete my account",
    )
    assert ts_client.post(f"/v1/admin/users/{fresh_creator.user.id}/delete/").status_code == 403
    del_resp = admin_client.post(f"/v1/admin/users/{fresh_creator.user.id}/delete/")
    assert del_resp.status_code == 200, del_resp.json()
    assert del_resp.json()["data"]["outcome"] == "deleted"
    assert not User.objects.filter(pk=fresh_creator.user.id).exists()

    # 2. Account with orders is safely anonymised, keeping financial/order rows and closing account ticket
    brand_c = make_brand("Keep Financial Brand")
    cr_c = make_creator("Financial Creator")
    open_order = order_services.create_order(
        actor=brand_c.user,
        brand=brand_c.user.brand,
        creator=cr_c.user.creator,
        source_type="offer",
        source_id=cr_c.user.id,
        title="Sponsored Reel",
        deliverables="1 Reel",
        brief="Brief",
        subtotal_paise=250_000,
        delivery_days=5,
        usage_rights=USAGE_RIGHTS,
    )
    ticket = SupportTicket.objects.create(
        user=cr_c.user,
        role="creator",
        topic=TicketTopic.ACCOUNT,
        subject="Delete my account (GDPR)",
    )

    blocked = admin_client.post(f"/v1/admin/users/{cr_c.user.id}/delete/", {"reason": "ticket"}, format="json")
    assert blocked.status_code == 409  # an open order blocks deletion
    Order.objects.filter(pk=open_order.pk).update(status="completed")

    anon_resp = admin_client.post(
        f"/v1/admin/users/{cr_c.user.id}/delete/",
        {"reason": "Account deletion support ticket"},
        format="json",
    )
    assert anon_resp.status_code == 200, anon_resp.json()
    assert anon_resp.json()["data"]["outcome"] == "anonymised"

    cr_c.user.refresh_from_db()
    cr_c.user.creator.refresh_from_db()
    ticket.refresh_from_db()
    assert cr_c.user.status == "deactivated"
    assert cr_c.user.email == f"deleted-{cr_c.user.id}@anonymised.local" and cr_c.user.phone is None
    assert not cr_c.user.has_usable_password()
    assert cr_c.user.creator.upi_id == ""
    assert ticket.status == TicketStatus.CLOSED
    assert Order.objects.filter(creator=cr_c.user.creator).exists()


def test_admin_kyc_remind_and_direct_approve_endpoints_and_kyc_status_exposure(
    make_brand: Any, make_creator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core import mail
    from django.utils import timezone

    from apps.identity import providers
    from apps.identity.models import AuditLog
    from apps.kyc.models import KycProfile, KycStatus, VerificationKind, VerificationRequest
    from apps.notifications.models import Notification

    sms_sent: list[tuple[str, str]] = []
    monkeypatch.setattr(providers, "send_sms_message", lambda phone, msg: sms_sent.append((phone, msg)) or True)

    fin_client, _ = _make_admin_client(role=AdminRole.FINANCE)
    ts_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    sa_client, _ = _make_admin_client(role=AdminRole.SUPER_ADMIN)

    brand_c = make_brand("KYC Status Brand", kyc=False)
    creator_c = make_creator("KYC Status Creator", kyc=False)
    brand_c.user.email = "brand_remind@linkloom.test"
    brand_c.user.save(update_fields=["email"])

    # 1. Normalized kycStatus + phone appear on creator & brand admin list and detail endpoints
    KycProfile.objects.create(user=brand_c.user, status=KycStatus.ACTION_NEEDED)
    b_list = ts_client.get("/v1/admin/users/brands/").json()["data"]
    b_item = next(x for x in b_list if x["id"] == str(brand_c.user.brand.id))
    assert b_item["kycStatus"] == "rejected" and b_item["phone"] == brand_c.user.phone
    b_detail = ts_client.get(f"/v1/admin/users/brands/{brand_c.user.brand.id}/").json()["data"]
    assert b_detail["kycStatus"] == "rejected" and b_detail["phone"] == brand_c.user.phone

    c_list = ts_client.get("/v1/admin/users/creators/").json()["data"]
    c_item = next(x for x in c_list if x["id"] == str(creator_c.user.creator.id))
    assert c_item["kycStatus"] == "not_started" and c_item["phone"] == creator_c.user.phone
    c_detail = ts_client.get(f"/v1/admin/users/creators/{creator_c.user.creator.id}/").json()["data"]
    assert c_detail["kycStatus"] == "not_started" and c_detail["phone"] == creator_c.user.phone

    # 2. POST /v1/admin/users/<user_id>/kyc/remind/ permissions, notifications, outbound, audit
    assert (
        fin_client.post(
            f"/v1/admin/users/{brand_c.user.id}/kyc/remind/",
            {"message": "Finish KYC", "reason": "Nudge"},
            format="json",
        ).status_code
        == 403
    )
    mail.outbox = []
    r_ok = ts_client.post(
        f"/v1/admin/users/{brand_c.user.id}/kyc/remind/",
        {"message": "Please upload PAN and bank details", "reason": "Monthly KYC drive"},
        format="json",
    )
    assert r_ok.status_code == 200, r_ok.json()
    assert r_ok.json()["data"]["audit"]["id"]
    assert r_ok.json()["data"]["notification"]["type"] == "kyc_reminder"
    notif_rem = Notification.objects.filter(user=brand_c.user, type="kyc_reminder").first()
    assert notif_rem is not None and notif_rem.body == "Please upload PAN and bank details"
    brand_notifs = brand_c.get("/v1/notifications/").json()["data"]
    assert any(n["type"] == "kyc_reminder" and n["body"] == "Please upload PAN and bank details" for n in brand_notifs)
    assert any(n["type"] == "kyc_reminder" for n in brand_c.get("/v1/notifications/?unread=true").json()["data"])
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["brand_remind@linkloom.test"]
    assert AuditLog.objects.filter(entity_id=str(brand_c.user.id), action="verification.remind").exists()

    # trust_safety or super_admin works on creator /accounts/ alias, GET /v1/notifications/, and SMS
    r_cr = sa_client.post(
        f"/v1/admin/users/accounts/{creator_c.user.id}/kyc/remind/",
        {"message": "Creator KYC nudge", "reason": "Reminder"},
        format="json",
    )
    assert r_cr.status_code == 200
    assert len(sms_sent) == 2
    assert sms_sent[0][0] == brand_c.user.phone and sms_sent[1][0] == creator_c.user.phone
    creator_notifs = creator_c.get("/v1/notifications/?unreadOnly=true").json()["data"]
    assert any(n["type"] == "kyc_reminder" and n["body"] == "Creator KYC nudge" for n in creator_notifs)

    # 3. POST /v1/admin/users/<user_id>/kyc/approve/ is super_admin-only and verifies without documents
    assert (
        ts_client.post(
            f"/v1/admin/users/{creator_c.user.id}/kyc/approve/",
            {"reason": "Manual bypass", "note": "Verified offline"},
            format="json",
        ).status_code
        == 403
    )
    assert fin_client.post(f"/v1/admin/users/{creator_c.user.id}/kyc/approve/", {}, format="json").status_code == 403

    # Add an open VerificationRequest for the creator with no documents to confirm it resolves too
    kyc_cr = KycProfile.objects.create(user=creator_c.user, status=KycStatus.PENDING)
    vr = VerificationRequest.objects.create(
        user=creator_c.user,
        kyc_profile=kyc_cr,
        kind=VerificationKind.CREATOR,
        sla_due_at=timezone.now(),
    )

    ap_ok = sa_client.post(
        f"/v1/admin/users/{creator_c.user.id}/kyc/approve/",
        {"reason": "Offline verification completed", "note": "Docs checked via email"},
        format="json",
    )
    assert ap_ok.status_code == 200, ap_ok.json()
    assert ap_ok.json()["data"]["kycStatus"] == "verified"

    vr.refresh_from_db()
    assert vr.status == "approved"
    assert creator_c.get("/v1/kyc/").json()["data"]["status"] == "verified"
    assert creator_c.get("/v1/auth/me/").json()["data"]["kycStatus"] == "verified"
    cr_detail = sa_client.get(f"/v1/admin/users/creators/{creator_c.user.creator.id}/").json()["data"]
    assert cr_detail["kycStatus"] == "verified"
    assert Notification.objects.filter(user=creator_c.user, type="kyc_verified").exists()
    assert AuditLog.objects.filter(entity_id=str(creator_c.user.id), action="verification.approve_direct").exists()
