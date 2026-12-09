"""POST /v1/admin/users/ with "profile": a super admin enters the whole creator or brand onboarding."""

from datetime import date
from typing import Any
from unittest import mock

import pytest

from apps.brands.models import Brand
from apps.creators.models import Creator, CreatorPackage
from apps.identity.models import AdminRole, AuditLog, User
from apps.identity.tests.test_admin_slice4 import _make_admin_client
from apps.kyc.models import KycProfile, KycStatus

pytestmark = pytest.mark.django_db

CREATE = "/v1/admin/users/"


def _years_ago(years: int) -> str:
    today = date.today()
    return date(today.year - years, today.month, min(today.day, 28)).isoformat()


def _creator_profile(**over: Any) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "displayName": "Asha Rao",
        "bio": "Food and travel in Telugu.",
        "location": "Hyderabad",
        "languages": ["Telugu", "English"],
        "categories": ["Food", "Travel"],
        "dob": "2000-05-05",
        "gender": "female",
        "primaryPlatform": "instagram",
        "instagram": {"handle": "asha.rao", "followersCount": 12500, "engagementRate": 4.2},
        "youtube": {"handle": "asharao", "url": "https://www.youtube.com/@asharao", "followersCount": 8000},
        "upiId": "asha@okhdfc",
        "packages": [{"title": "1 Reel", "platform": "instagram", "price": 499950, "deliveryDays": 7, "active": True}],
        "portfolio": [{"url": "https://example.com/work"}],
    }
    profile.update(over)
    return profile


def _body(account_type: str = "creator", profile: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "accountType": account_type,
        "fullName": "Asha Rao",
        "email": "asha@example.com",
        "phone": "9876543210",
        "sendInvite": True,
        "reason": "Onboarding a partner: met at the Hyderabad event",
        "note": "met at the Hyderabad event",
    }
    if account_type == "brand":
        body["brandName"] = "Nimbu Foods"
    if profile is not None:
        body["profile"] = profile
    body.update(over)
    return body


def _post(body: dict[str, Any]) -> Any:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    with mock.patch("apps.identity.providers.send_email_message", return_value=True):
        return adm.post(CREATE, body, format="json")


# --- Creator ---------------------------------------------------------------------------------------


def test_creator_profile_saved_with_account() -> None:
    r = _post(_body(profile=_creator_profile()))
    assert r.status_code == 201, r.json()
    data = r.json()["data"]
    creator = Creator.objects.get(pk=data["profileId"])
    assert str(creator.user_id) == data["userId"]
    assert creator.display_name == "Asha Rao" and creator.location == "Hyderabad"
    assert creator.social_media_links["languages"] == ["Telugu", "English"]
    assert creator.social_media_links["instagram"] == "asha.rao"
    assert creator.social_media_links["youtube"] == "asharao"
    assert creator.platform_stats["instagram"]["followersCount"] == 12500
    assert creator.platform_stats["youtube"]["followersCount"] == 8000
    assert creator.follower_count == 12500
    assert creator.dob == date(2000, 5, 5) and creator.gender == "female"
    assert creator.upi_id == "asha@okhdfc"
    assert creator.categories == ["Food", "Travel"]
    assert [p["url"] for p in creator.portfolio] == ["https://example.com/work"]
    package = CreatorPackage.objects.get(creator=creator)
    assert package.price_paise == 499950 and package.delivery_days == 7 and package.active
    assert package.deliverables == "1 Reel"  # left out: the title stands in

    user = User.objects.get(pk=data["userId"])
    assert user.phone == "+919876543210"
    me = _client_for(user).get("/v1/auth/me/").json()["data"]
    assert me["needsOnboarding"] is False


def test_creator_profile_never_marks_verified() -> None:
    r = _post(_body(profile=_creator_profile()))
    creator = Creator.objects.get(pk=r.json()["data"]["profileId"])
    assert creator.verified is False
    assert not any(v.get("verified") for v in creator.platform_stats.values())
    assert not KycProfile.objects.filter(user=creator.user, status=KycStatus.VERIFIED).exists()


def test_youtube_url_alone_gives_the_handle() -> None:
    profile = _creator_profile(youtube={"url": "https://www.youtube.com/@asharao", "followersCount": 8000})
    r = _post(_body(profile=profile))
    assert r.status_code == 201, r.json()
    creator = Creator.objects.get(pk=r.json()["data"]["profileId"])
    assert creator.social_media_links["youtube"] == "asharao"


def test_profile_phone_used_when_top_level_phone_missing() -> None:
    body = _body(profile=_creator_profile(phone="9876500000"))
    body.pop("phone")
    r = _post(body)
    assert r.status_code == 201, r.json()
    assert User.objects.get(pk=r.json()["data"]["userId"]).phone == "+919876500000"


def test_profile_phone_conflicting_with_account_phone_is_refused() -> None:
    r = _post(_body(profile=_creator_profile(phone="9876500000")))
    assert r.status_code == 400
    assert "phone" in r.json()["error"]["details"]["profile"]


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"dob": _years_ago(17)}, "dob"),
        ({"gender": "unknown"}, "gender"),
        ({"primaryPlatform": "tiktok"}, "primaryPlatform"),
        ({"bio": "x" * 2001}, "bio"),
        ({"upiId": "not a upi"}, "upiId"),
        ({"instagram": {"handle": "a", "followersCount": -1}}, "instagram"),
        ({"packages": [{"title": "Reel", "platform": "instagram", "price": 10, "deliveryDays": 7}]}, "packages"),
        ({"portfolio": [{"url": "javascript:alert(1)"}]}, "portfolio"),
        ({"verified": True}, "verified"),
        ({"avatarUploadId": "00000000-0000-0000-0000-000000000000"}, "avatarUploadId"),
    ],
)
def test_invalid_creator_profile_creates_nothing(over: dict[str, Any], field: str) -> None:
    r = _post(_body(profile=_creator_profile(**over)))
    assert r.status_code == 400, r.json()
    assert field in r.json()["error"]["details"]["profile"], r.json()
    assert not User.objects.filter(email="asha@example.com").exists()
    assert not AuditLog.objects.filter(action="account.create").exists()


def test_failure_while_saving_profile_rolls_back_account() -> None:
    with mock.patch("apps.creators.services.create_package", side_effect=RuntimeError("boom")):
        r = _post(_body(profile=_creator_profile()))
    assert r.status_code == 500
    assert not User.objects.filter(email="asha@example.com").exists()
    assert not Creator.objects.filter(display_name="Asha Rao").exists()


def test_profile_must_be_an_object() -> None:
    r = _post(_body(profile=["nope"]))
    assert r.status_code == 400 and "profile" in r.json()["error"]["details"]


def test_creator_audit_keeps_profile_masks_upi_and_never_password() -> None:
    secret = "Temp-pass-4821"
    r = _post(_body(profile=_creator_profile(), sendInvite=False, password=secret))
    assert r.status_code == 201, r.json()
    entry = AuditLog.objects.get(action="account.create")
    profile = entry.metadata["profile"]
    assert profile["location"] == "Hyderabad" and profile["languages"] == ["Telugu", "English"]
    assert profile["upiId"] == "as***@okhdfc"
    everything = str(list(AuditLog.objects.values_list("metadata", flat=True)))
    assert "asha@okhdfc" not in everything and secret not in everything


def test_without_profile_behaves_as_before() -> None:
    r = _post(_body())
    assert r.status_code == 201, r.json()
    creator = Creator.objects.get(pk=r.json()["data"]["profileId"])
    assert creator.display_name == "Asha Rao" and not creator.packages.exists()
    assert "profile" not in AuditLog.objects.get(action="account.create").metadata


# --- Brand -----------------------------------------------------------------------------------------


def _brand_profile(**over: Any) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "name": "Nimbu Foods",
        "contactName": "Ravi Teja",
        "email": "ravi@nimbu.in",
        "legalName": "Nimbu Foods Private Limited",
        "industry": "Food & Beverage",
        "website": "nimbu.in",
        "about": "Fresh lemon drinks.",
        "gstin": "36AABCN1234F1Z5",
        "stateCode": "36",
        "billingAddress": "Plot 4, Madhapur",
        "city": "Hyderabad",
        "instagram": "nimbufoods",
        "linkedin": "https://www.linkedin.com/company/nimbu",
    }
    profile.update(over)
    return profile


def test_brand_profile_saved_with_account() -> None:
    r = _post(_body("brand", profile=_brand_profile()))
    assert r.status_code == 201, r.json()
    brand = Brand.objects.get(pk=r.json()["data"]["profileId"])
    assert brand.name == "Nimbu Foods" and brand.contact_name == "Ravi Teja"
    assert brand.legal_name == "Nimbu Foods Private Limited" and brand.gstin == "36AABCN1234F1Z5"
    assert brand.state_code == "36" and brand.website == "https://nimbu.in"
    assert brand.instagram == "nimbufoods" and brand.linkedin == "https://www.linkedin.com/company/nimbu"
    assert brand.location == "Hyderabad"
    assert brand.reg_verified is False


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"website": "not a url at all"}, "website"),
        ({"email": "nope"}, "email"),
        ({"regVerified": True}, "regVerified"),
        ({"gstinStatus": "active"}, "gstinStatus"),
    ],
)
def test_invalid_brand_profile_creates_nothing(over: dict[str, Any], field: str) -> None:
    r = _post(_body("brand", profile=_brand_profile(**over)))
    assert r.status_code == 400, r.json()
    assert field in r.json()["error"]["details"]["profile"], r.json()
    assert not User.objects.filter(email="asha@example.com").exists()


def test_brand_profile_without_any_phone_is_accepted() -> None:
    body = _body("brand", profile=_brand_profile())
    body.pop("phone")
    r = _post(body)
    assert r.status_code == 201, r.json()


# --- helpers ---------------------------------------------------------------------------------------


def _client_for(user: User) -> Any:
    from rest_framework.test import APIClient
    from rest_framework_simplejwt.tokens import RefreshToken

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client
