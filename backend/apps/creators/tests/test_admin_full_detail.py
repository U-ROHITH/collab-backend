import uuid
from importlib import import_module
from typing import Any

import pytest
from django.apps import apps
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.media import unwrap_signed_media_url
from apps.creators.models import ApprovalStatus, Creator, CreatorPackage, Platform
from apps.creators.tests.test_avatar_visibility import _upload_avatar
from apps.identity.models import AdminRole, Role, User
from apps.identity.services import issue_admin_tokens, update_user_phone
from apps.kyc.models import KycProfile, KycStatus
from apps.uploads.tests.test_uploads import png_with_gps_exif, staging_key, start

pytestmark = pytest.mark.django_db


def _super_admin() -> APIClient:
    admin = User.objects.create_user(
        email=f"sa_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=AdminRole.SUPER_ADMIN,
        is_staff=True,
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(admin).access}")
    return client


def test_creator_profile_persists_dob_gender_portfolio_phone_and_admin_detail_works_for_unapproved(
    make_creator: Any, fake_storage: Any
) -> None:
    cr_client = make_creator("Unapproved Creator", approved=False, kyc=False)
    user = cr_client.user
    creator = user.creator
    assert creator.approval_status == ApprovalStatus.PENDING
    KycProfile.objects.update_or_create(user=user, defaults={"status": KycStatus.NOT_STARTED})

    # Upload avatar and gallery image
    _upload_avatar(cr_client, fake_storage)
    img = png_with_gps_exif()
    g_up = start(cr_client, "gallery", "image/png", len(img)).json()["data"]["upload"]
    fake_storage.put("private", staging_key(g_up["id"]), img, "image/png")
    assert cr_client.post(f"/v1/uploads/{g_up['id']}/complete/").status_code == 200

    # Save dob, gender, portfolio, phone, location, socials, upiId via PATCH /v1/creators/me/
    user.full_name = "Aarav Sharma"
    user.last_login = timezone.now()
    user.save(update_fields=["full_name", "last_login"])

    patch_resp = cr_client.patch(
        "/v1/creators/me/",
        {
            "displayName": "Aarav Tech",
            "bio": "Tech reviews and unboxings",
            "categories": ["Tech", "Gadgets"],
            "city": "Bengaluru",
            "region": "Karnataka",
            "primaryPlatform": "youtube",
            "languages": ["English", "Hindi"],
            "repliesWithin": "6h",
            "upiId": "aarav.tech@ybl",
            "phone": "98765 11223",
            "dob": "1997-08-15",
            "gender": "male",
            "portfolio": [
                {"url": "https://cdn.example.com/work/reel1.mp4", "title": "Flagship Phone Review"},
            ],
            "instagram": {
                "handle": "@aarav.tech",
                "followersCount": 18000,
                "avgViews": 6000,
                "engagementRate": 4.2,
            },
            "youtube": {
                "handle": "https://www.youtube.com/@aaravtech",
                "followersCount": 42000,
                "avgViews": 15000,
                "engagementRate": 5.5,
            },
        },
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()
    me = cr_client.get("/v1/creators/me/").json()["data"]
    assert me["dob"] == "1997-08-15"
    assert me["gender"] == "male"
    assert me["phone"] == "+919876511223"
    assert len(me["portfolio"]) == 1
    assert "/v1/media/signed/?" in me["portfolio"][0]["url"]
    assert me["portfolio"][0]["title"] == "Flagship Phone Review"

    # Re-submitting signed portfolio URL back into PATCH /v1/creators/me/ unwraps cleanly
    repatch = cr_client.patch("/v1/creators/me/", {"portfolio": me["portfolio"]}, format="json")
    assert repatch.status_code == 200
    creator.refresh_from_db()
    user.refresh_from_db()
    assert user.phone == "+919876511223"
    assert creator.phone == "+919876511223"
    assert creator.portfolio == [
        {"url": "https://cdn.example.com/work/reel1.mp4", "title": "Flagship Phone Review", "platform": "web"}
    ]

    # Create both an active and an inactive package
    p1 = CreatorPackage.objects.create(
        creator=creator,
        title="YouTube Integration",
        platform=Platform.YOUTUBE,
        deliverables="1 dedicated video",
        price_paise=450_000,
        delivery_days=7,
        active=True,
    )
    p2 = CreatorPackage.objects.create(
        creator=creator,
        title="Archived Reel",
        platform=Platform.INSTAGRAM,
        deliverables="1 reel",
        price_paise=150_000,
        delivery_days=3,
        active=False,
    )

    # Super Admin creators list includes followers, handle (primary platform), and city
    sa = _super_admin()
    list_resp = sa.get("/v1/admin/users/creators/?q=Aarav")
    assert list_resp.status_code == 200
    item = next(c for c in list_resp.json()["data"] if c["id"] == str(creator.id))
    assert item["followers"] == 60000
    assert item["handle"] == "aaravtech"
    assert item["city"] == "Bengaluru"
    assert item["phone"] == "+919876511223"

    # Super Admin creator detail returns all fields even for an unapproved creator
    detail_resp = sa.get(f"/v1/admin/users/creators/{creator.id}/")
    assert detail_resp.status_code == 200, detail_resp.json()
    d = detail_resp.json()["data"]
    assert d["displayName"] == "Aarav Tech"
    assert d["bio"] == "Tech reviews and unboxings"
    assert d["categories"] == ["Tech", "Gadgets"]
    assert d["location"] == "Bengaluru, Karnataka"
    assert d["city"] == "Bengaluru"
    assert d["region"] == "Karnataka"
    assert d["state"] == "Karnataka"
    assert d["primaryPlatform"] == "youtube"
    assert d["languages"] == ["English", "Hindi"]
    assert d["upiId"] == "aarav.tech@ybl"
    assert d["phone"] == "+919876511223"
    assert d["avatarUrl"] and "/v1/media/signed/?" in d["avatarUrl"]
    assert d["dob"] == "1997-08-15"
    assert d["gender"] == "male"
    assert len(d["portfolio"]) == 1
    assert "/v1/media/signed/?" in d["portfolio"][0]["url"]
    assert d["portfolio"][0]["title"] == "Flagship Phone Review"
    assert d["instagram"] == {
        "handle": "aarav.tech",
        "url": "https://www.instagram.com/aarav.tech/",
        "followersCount": 18000,
        "avgViews": 6000,
        "engagementRate": 4.2,
        "verified": False,
    }
    assert d["youtube"] == {
        "handle": "aaravtech",
        "url": "https://www.youtube.com/@aaravtech",
        "followersCount": 42000,
        "avgViews": 15000,
        "engagementRate": 5.5,
        "verified": False,
    }
    assert d["followers"] == 60000
    assert d["engagementRate"] == 5.5
    assert d["packages"] == [
        {
            "id": str(p.id),
            "title": p.title,
            "platform": p.platform,
            "deliverables": p.deliverables,
            "price": p.price_paise,
            "deliveryDays": p.delivery_days,
            "active": p.active,
        }
        for p in (p2, p1)
    ]
    assert d["slug"] == creator.slug
    assert d["verified"] is False
    assert d["rating"] is None
    assert d["reviewCount"] == 0
    assert d["repliesWithin"] == "6h"
    gallery_item = creator.media.get()
    assert len(d["gallery"]) == 1
    (gallery,) = d["gallery"]
    assert set(gallery) == {"url", "title"}
    assert unwrap_signed_media_url(gallery["url"]) == gallery_item.url
    assert gallery["title"] == gallery_item.upload.original_filename
    assert d["user"]["id"] == str(user.id)
    assert d["user"]["email"] == user.email
    assert d["user"]["fullName"] == "Aarav Sharma"
    assert d["user"]["phone"] == "+919876511223"
    assert d["user"]["dateJoined"] is not None
    assert d["user"]["lastLogin"] is not None


def test_admin_creator_detail_null_unconnected_platforms(make_creator: Any) -> None:
    cr_client = make_creator("Minimal Creator", approved=False, kyc=False)
    sa = _super_admin()
    d = sa.get(f"/v1/admin/users/creators/{cr_client.user.creator.id}/").json()["data"]
    assert d["instagram"] is None
    assert d["youtube"] is None
    assert d["followers"] == 0
    assert d["portfolio"] == []


def test_admin_creator_list_uses_primary_handle_when_platform_is_selected(make_creator: Any) -> None:
    client = make_creator("Primary Platform Creator")
    response = client.patch(
        "/v1/creators/me/",
        {"primaryPlatform": "youtube", "instagram": {"handle": "secondary", "followersCount": 100}},
        format="json",
    )
    assert response.status_code == 200, response.json()

    response = _super_admin().get("/v1/admin/users/creators/")
    assert response.status_code == 200, response.json()
    (item,) = response.json()["data"]
    assert item["handle"] == ""
    assert item["followers"] == 100
    assert item["city"] == ""


def test_backfill_creator_phone_preserves_existing_profile_phones(make_creator: Any) -> None:
    legacy_user = make_creator("Legacy Creator").user
    existing_user = make_creator("Existing Creator").user
    Creator.objects.filter(user=legacy_user).update(phone="")
    Creator.objects.filter(user=existing_user).update(phone="+919999999999")
    unclaimed = Creator.objects.create(display_name="Unclaimed Creator", slug="unclaimed")

    migration = import_module("apps.creators.migrations.0013_backfill_creator_phone")
    migration.backfill_creator_phones(apps, connection.schema_editor())

    assert Creator.objects.get(user=legacy_user).phone == legacy_user.phone
    assert Creator.objects.get(user=existing_user).phone == "+919999999999"
    unclaimed.refresh_from_db()
    assert unclaimed.phone == ""


def test_updating_phone_through_stale_user_keeps_creator_in_sync(make_creator: Any) -> None:
    stale_user = make_creator().user
    current_user = User.objects.get(pk=stale_user.pk)
    original_phone = stale_user.phone
    update_user_phone(user=current_user, raw_phone="98765 11223")

    update_user_phone(user=stale_user, raw_phone=original_phone)

    current_user.refresh_from_db()
    assert current_user.phone == original_phone
    assert current_user.creator.phone == original_phone


def test_admin_brand_detail_returns_all_saved_fields_and_user_metadata(make_brand: Any) -> None:
    br_client = make_brand("Verda Skincare", kyc=False)
    owner = br_client.user
    brand = owner.brand
    owner.full_name = "Meera Nair"
    owner.last_login = timezone.now()
    owner.save(update_fields=["full_name", "last_login"])

    patch_resp = br_client.patch(
        "/v1/brands/me/",
        {
            "name": "Verda Skincare Labs",
            "about": "Clean botanical skincare from Kochi.",
            "website": "https://verdaskincare.in",
            "industry": "Beauty",
            "legalName": "Verda Botanicals Pvt Ltd",
            "gstin": "32AABCV1234F1Z5",
            "gstinStatus": "pending",
            "stateCode": "32",
            "billingAddress": {"line1": "MG Road", "city": "Kochi", "state": "Kerala", "pincode": "682016"},
            "contactName": "Meera Nair",
            "phone": "98450 22334",
            "email": "partnerships@verdaskincare.in",
            "logoUrl": "https://cdn.example.com/brands/verda-logo.png",
            "instagram": "https://instagram.com/verdaskincare",
            "linkedin": "https://linkedin.com/company/verda-skincare",
            "twitter": "https://x.com/verdaskincare",
            "youtube": "https://youtube.com/@verdaskincare",
            "socialLinks": {"pinterest": "https://pinterest.com/verdaskincare"},
        },
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()
    brand.refresh_from_db()
    owner.refresh_from_db()
    assert brand.phone == "+919845022334"
    assert owner.phone == "+919845022334"

    sa = _super_admin()
    detail_resp = sa.get(f"/v1/admin/users/brands/{brand.id}/")
    assert detail_resp.status_code == 200, detail_resp.json()
    d = detail_resp.json()["data"]
    assert d["name"] == "Verda Skincare Labs"
    assert d["about"] == "Clean botanical skincare from Kochi."
    assert d["website"] == "https://verdaskincare.in"
    assert d["industry"] == "Beauty"
    assert d["legalName"] == "Verda Botanicals Pvt Ltd"
    assert d["gstin"] == "32AABCV1234F1Z5"
    assert d["gstinStatus"] == "pending"
    assert d["stateCode"] == "32"
    assert d["billingAddress"]["city"] == "Kochi"
    assert d["contactName"] == "Meera Nair"
    assert d["phone"] == "+919845022334"
    assert d["email"] == "partnerships@verdaskincare.in"
    assert d["logoUrl"] and "/v1/media/signed/?" in d["logoUrl"]
    assert d["instagram"] == "https://instagram.com/verdaskincare"
    assert d["linkedin"] == "https://linkedin.com/company/verda-skincare"
    assert d["twitter"] == "https://x.com/verdaskincare"
    assert d["youtube"] == "https://youtube.com/@verdaskincare"
    assert d["socials"]["instagram"] == "https://instagram.com/verdaskincare"
    assert d["socialLinks"] == d["socials"]
    assert d["socials"]["pinterest"] == "https://pinterest.com/verdaskincare"
    assert d["user"]["id"] == str(owner.id)
    assert d["user"]["email"] == owner.email
    assert d["user"]["fullName"] == "Meera Nair"
    assert d["user"]["phone"] == "+919845022334"
    assert d["user"]["dateJoined"] is not None
    assert d["user"]["lastLogin"] is not None
