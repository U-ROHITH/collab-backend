import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.identity.models import AdminRole, Role, User
from apps.identity.services import issue_admin_tokens

pytestmark = pytest.mark.django_db


def _make_admin_client(role: str = AdminRole.SUPER_ADMIN) -> APIClient:
    admin = User.objects.create_user(
        email=f"sa_{role}_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="AdminPass123!",
        role=Role.ADMIN,
        admin_role=role,
        is_staff=True,
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(admin).access}")
    return client


def test_creator_self_profile_dob_gender_portfolio_categories(creator: APIClient) -> None:
    today = timezone.localdate()
    dob_25 = date(today.year - 25, 1, 15) if (today.month, today.day) >= (1, 15) else date(today.year - 26, 1, 15)

    res = creator.patch(
        "/v1/creators/me/",
        {
            "dateOfBirth": dob_25.isoformat(),
            "gender": "female",
            "upiId": "ananya@upi",
            "phone": "+919876500001",
            "languages": ["English", "Hindi"],
            "categories": ["fashion", "beauty"],
            "platforms": {
                "instagram": {"handle": "@ananya_creates", "followersCount": 42000, "engagementRate": 4.2},
            },
            "portfolio": [
                {"title": "Skincare Reel", "url": "https://www.instagram.com/reel/abc123", "platform": "instagram"},
                {"title": "Review Video", "url": "https://youtu.be/xyz789"},
                {"title": "Blog Feature", "url": "https://ananya.in/work"},
            ],
        },
        format="json",
    )
    assert res.status_code == 200, res.json()
    body = res.json()["data"]
    assert body["dateOfBirth"] == dob_25.isoformat()
    assert body["dob"] == dob_25.isoformat()
    assert body["gender"] == "female"
    assert body["upiId"] == "ananya@upi"
    assert body["phone"] == "+919876500001"
    assert body["languages"] == ["English", "Hindi"]
    assert len(body["platforms"]) == 1
    assert [(p["title"], p["platform"]) for p in body["portfolio"]] == [
        ("Skincare Reel", "instagram"),
        ("Review Video", "youtube"),
        ("Blog Feature", "web"),
    ]
    assert all(p["url"].startswith("/v1/media/signed/") for p in body["portfolio"])

    creator.user.creator.refresh_from_db()
    assert creator.user.creator.portfolio == [
        {"title": "Skincare Reel", "url": "https://www.instagram.com/reel/abc123", "platform": "instagram"},
        {"title": "Review Video", "url": "https://youtu.be/xyz789", "platform": "youtube"},
        {"title": "Blog Feature", "url": "https://ananya.in/work", "platform": "web"},
    ]

    # Verify GET /v1/creators/me/ matches
    me = creator.get("/v1/creators/me/").json()["data"]
    assert me["dateOfBirth"] == dob_25.isoformat()
    assert me["dob"] == dob_25.isoformat()
    assert me["portfolio"] == body["portfolio"]

    # Null gender clears to empty string
    clear_res = creator.patch("/v1/creators/me/", {"gender": None}, format="json")
    assert clear_res.status_code == 200
    assert clear_res.json()["data"]["gender"] == ""


def test_creator_profile_validation_bounds(creator: APIClient) -> None:
    today = timezone.localdate()

    # Future DOB rejected
    future = (today + timedelta(days=1)).isoformat()
    assert creator.patch("/v1/creators/me/", {"dateOfBirth": future}, format="json").status_code == 400

    # Under 18 DOB rejected
    under_18 = date(today.year - 17, today.month, min(today.day, 28)).isoformat()
    assert creator.patch("/v1/creators/me/", {"dateOfBirth": under_18}, format="json").status_code == 400

    # Invalid gender choice rejected
    assert creator.patch("/v1/creators/me/", {"gender": "alien"}, format="json").status_code == 400

    # Portfolio > 8 items rejected
    items = [{"title": f"Item {i}", "url": f"https://example.com/{i}", "platform": "web"} for i in range(9)]
    assert creator.patch("/v1/creators/me/", {"portfolio": items}, format="json").status_code == 400

    # Invalid portfolio platform rejected
    bad_plat = [{"title": "Bad", "url": "https://tiktok.com/@x", "platform": "tiktok"}]
    assert creator.patch("/v1/creators/me/", {"portfolio": bad_plat}, format="json").status_code == 400

    # > 5 categories returns 400 (instead of DB 500)
    too_many_cats = ["a", "b", "c", "d", "e", "f"]
    assert creator.patch("/v1/creators/me/", {"categories": too_many_cats}, format="json").status_code == 400


def test_public_creator_age_filters_and_admin_dob_privacy(make_creator: Any, anon: APIClient) -> None:
    c1 = make_creator("Twenty Four")
    c2 = make_creator("Thirty Two")

    c1.patch(
        "/v1/creators/me/",
        {
            "dateOfBirth": "2002-01-01",
            "gender": "female",
            "languages": ["English"],
            "portfolio": [{"title": "Reel", "url": "https://instagram.com/reel/1", "platform": "instagram"}],
        },
        format="json",
    )
    c2.patch(
        "/v1/creators/me/",
        {"dateOfBirth": "1994-01-01", "gender": "male", "languages": ["Hindi"]},
        format="json",
    )

    today = timezone.localdate()
    expected_age_c1 = today.year - 2002 - ((today.month, today.day) < (1, 1))
    expected_age_c2 = today.year - 1994 - ((today.month, today.day) < (1, 1))

    # Public detail: exposes age, gender, portfolio, languages — NEVER dob / dateOfBirth
    detail_res = anon.get(f"/v1/creators/{c1.user.creator.id}/")
    assert detail_res.status_code == 200
    detail = detail_res.json()["data"]
    assert detail["age"] == expected_age_c1
    assert detail["gender"] == "female"
    assert detail["languages"] == ["English"]
    assert len(detail["portfolio"]) == 1
    assert detail["portfolio"][0]["title"] == "Reel"
    assert detail["portfolio"][0]["platform"] == "instagram"
    assert detail["portfolio"][0]["url"].startswith("/v1/media/signed/")
    assert "dob" not in detail
    assert "dateOfBirth" not in detail

    # Discovery search filters: gender + minAge + maxAge
    list_res = anon.get(
        f"/v1/creators/?gender=female&minAge={expected_age_c1 - 1}&maxAge={expected_age_c1 + 1}"
    )
    assert list_res.status_code == 200
    items = list_res.json()["data"]
    assert [it["id"] for it in items] == [str(c1.user.creator.id)]
    assert items[0]["age"] == expected_age_c1
    assert "dob" not in items[0]
    assert "dateOfBirth" not in items[0]

    list_res_male = anon.get(f"/v1/creators/?gender=male&minAge={expected_age_c2}")
    assert [it["id"] for it in list_res_male.json()["data"]] == [str(c2.user.creator.id)]

    # Super Admin detail gets dateOfBirth, dob, age, gender, upiId, phone
    admin = _make_admin_client(AdminRole.SUPER_ADMIN)
    admin_res = admin.get(f"/v1/admin/users/creators/{c1.user.creator.id}/")
    assert admin_res.status_code == 200
    admin_data = admin_res.json()["data"]
    assert admin_data["dateOfBirth"] == "2002-01-01"
    assert admin_data["dob"] == "2002-01-01"
    assert admin_data["age"] == expected_age_c1
    assert admin_data["gender"] == "female"
