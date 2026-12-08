"""Creator profile edits: bad-but-plausible input is a 400 or a clean no-op, never a 500; nothing private leaks."""

from typing import Any

import pytest
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db

ME = "/v1/creators/me/"


def _me(client: APIClient) -> dict[str, Any]:
    return client.get(ME).json()["data"]


def test_date_of_birth_is_never_public(creator: APIClient, anon: APIClient) -> None:
    assert creator.patch(ME, {"dob": "1999-04-01"}, format="json").status_code == 200
    card = anon.get("/v1/creators/").json()["data"][0]
    assert "dob" not in card
    assert "dob" not in anon.get(f"/v1/creators/{card['id']}/").json()["data"]
    assert _me(creator)["dob"] == "1999-04-01"  # the creator still sees their own


def test_removing_the_photo_with_null_clears_it(creator: APIClient) -> None:
    creator.patch(ME, {"avatarUrl": "https://cdn.example.com/a.webp"}, format="json")
    resp = creator.patch(ME, {"avatarUrl": None}, format="json")
    assert resp.status_code == 200, resp.json()
    assert not _me(creator)["avatarUrl"]


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "not a url", "http://insecure.example.com/a.png"])
def test_avatar_must_be_an_https_url(creator: APIClient, bad: str) -> None:
    assert creator.patch(ME, {"avatarUrl": bad}, format="json").status_code == 400


def test_too_long_values_are_400_not_500(creator: APIClient) -> None:
    long_url = "https://cdn.example.com/" + "a" * 490
    assert creator.patch(ME, {"avatarUrl": long_url}, format="json").status_code == 400
    assert creator.patch(ME, {"location": "x" * 100}, format="json").status_code == 400
    resp = creator.patch(ME, {"city": "c" * 60, "region": "r" * 60}, format="json")
    assert resp.status_code == 400 and "location" in str(resp.json()["error"]["details"]).lower()


def test_changing_city_keeps_region_and_blank_clears(creator: APIClient) -> None:
    creator.patch(ME, {"city": "Mumbai", "region": "Maharashtra"}, format="json")
    creator.patch(ME, {"city": "Pune"}, format="json")
    me = _me(creator)
    assert (me["city"], me["region"]) == ("Pune", "Maharashtra")
    creator.patch(ME, {"city": "", "region": ""}, format="json")
    me = _me(creator)
    assert (me["city"], me["region"], me["location"]) == ("", "", "")


def test_removing_follower_stats_clears_the_follower_count(creator: APIClient, anon: APIClient) -> None:
    creator.patch(ME, {"platforms": {"instagram": {"handle": "a", "followersCount": 30000}}}, format="json")
    assert _me(creator)["followerCount"] == 30000
    creator.patch(ME, {"platforms": {"instagram": None}}, format="json")
    assert _me(creator)["followerCount"] is None
    assert anon.get("/v1/creators/?minFollowers=1000").json()["data"] == []


def test_category_filter_matches_whole_categories(make_creator: Any, anon: APIClient) -> None:
    a = make_creator("Smart Home Guy")
    b = make_creator("Art Person")
    a.patch(ME, {"categories": ["Smart Home"]}, format="json")
    b.patch(ME, {"categories": ["Art"]}, format="json")
    names = [c["displayName"] for c in anon.get("/v1/creators/?category=art").json()["data"]]
    assert names == ["Art Person"]


def test_creator_upi_id_private_validated_and_synced(make_creator: Any, anon: APIClient) -> None:
    from apps.identity.models import AdminRole, Role, User
    from apps.identity.services import issue_admin_tokens
    from apps.kyc.models import KycProfile

    creator = make_creator("UPI Test", kyc=False)
    KycProfile.objects.create(user=creator.user)

    # Invalid UPI rejected with 400
    bad = creator.patch(ME, {"upiId": "not_a_upi"}, format="json")
    assert bad.status_code == 400
    assert "upiId" in bad.json()["error"]["details"]

    # Valid UPI saved, returned on /creators/me/, and synced to editable KycProfile
    ok = creator.patch(ME, {"upiId": "ananya.rao@okicici"}, format="json")
    assert ok.status_code == 200, ok.json()
    assert ok.json()["data"]["upiId"] == "ananya.rao@okicici"
    assert _me(creator)["upiId"] == "ananya.rao@okicici"

    kyc = KycProfile.objects.get(user=creator.user)
    assert kyc.upi_id_masked == "an***@okicici"
    assert kyc.payout_method == "upi"

    # Never leaked on public creator list or detail
    card = anon.get("/v1/creators/").json()["data"][0]
    assert "upiId" not in card
    assert "upiId" not in anon.get(f"/v1/creators/{card['id']}/").json()["data"]

    # Visible to Trust & Safety / Super Admin
    admin = User.objects.create_user(
        email="ts_upi@linkloom.test", role=Role.ADMIN, admin_role=AdminRole.TRUST_SAFETY, is_staff=True
    )
    adm = APIClient()
    adm.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(admin).access}")
    detail = adm.get(f"/v1/admin/users/creators/{creator.user.creator.id}/")
    assert detail.status_code == 200
    assert detail.json()["data"]["upiId"] == "ananya.rao@okicici"

    # Clearing via null or blank works
    cleared = creator.patch(ME, {"upiId": ""}, format="json")
    assert cleared.status_code == 200
    assert cleared.json()["data"]["upiId"] is None


@pytest.mark.parametrize(
    ("raw_upi", "expected"),
    [
        ("rickybandi811@ybl", "rickybandi811@ybl"),
        ("9381946904@ybl", "9381946904@ybl"),
        ("  Ricky.Bandi_1-2@OKICICI  ", "ricky.bandi_1-2@okicici"),
        ("first.last_1-2@okicici", "first.last_1-2@okicici"),
        ("merchant@icici", "merchant@icici"),
        ("shop.pay@ok.sbi", "shop.pay@ok.sbi"),
        ("creator-1@waicici", "creator-1@waicici"),
        ("user99@paytm2", "user99@paytm2"),
    ],
)
def test_creator_patch_accepts_all_valid_upi_formats(
    make_creator: Any, raw_upi: str, expected: str
) -> None:
    creator = make_creator("UPI Formats", kyc=False)
    resp = creator.patch(ME, {"upiId": raw_upi}, format="json")
    assert resp.status_code == 200, resp.json()
    assert resp.json()["data"]["upiId"] == expected


@pytest.mark.parametrize("bad_upi", ["not_a_upi", "a@b@ybl", "ricky bandi@ybl", "@ybl", "ab@a", "user!@ybl"])
def test_creator_patch_rejects_malformed_upi(make_creator: Any, bad_upi: str) -> None:
    creator = make_creator("Bad UPI", kyc=False)
    resp = creator.patch(ME, {"upiId": bad_upi}, format="json")
    assert resp.status_code == 400
    assert "upiId" in resp.json()["error"]["details"]


def test_setup_step4_resubmits_signed_avatar_and_allows_phoneless_creator(
    make_creator: Any, fake_storage: Any
) -> None:
    from apps.creators.tests.test_avatar_visibility import _upload_avatar
    from apps.identity.models import Role, User
    from apps.identity.services import complete_signup, issue_tokens

    # Simulate a Google OAuth / email-OTP creator without user.phone
    user = User.objects.create_user(email="setupstep4@example.com")
    complete_signup(user=user, role=Role.CREATOR, full_name="Step4 Creator", display_name="Step4 Creator")
    assert not user.phone

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user).access}")

    # Upload an avatar -> GET /v1/creators/me/ returns a signed /v1/media/signed/?... avatarUrl
    _upload_avatar(client, fake_storage)
    me_before = _me(client)
    signed_avatar = me_before["avatarUrl"]
    assert signed_avatar and "/v1/media/signed/?" in signed_avatar

    # Step 4 ("Photo and payout"): frontend re-submits signed avatarUrl + upiId (and optional empty phone)
    patch_resp = client.patch(
        ME,
        {
            "avatarUrl": signed_avatar,
            "upiId": "9381946904@ybl",
            "phone": "",
        },
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()
    data = patch_resp.json()["data"]
    assert data["upiId"] == "9381946904@ybl"
    assert "/v1/media/signed/?" in data["avatarUrl"]

    # Stored avatar_url must be the unwrapped underlying URL (not double-signed)
    user.creator.refresh_from_db()
    assert user.creator.avatar_url.startswith("https://")
    assert "/v1/media/signed/" not in user.creator.avatar_url

    # Invalid phone when non-empty is still rejected, and tampered signed avatar URL is rejected
    assert client.patch(ME, {"phone": "12345"}, format="json").status_code == 422
    tampered = f"{signed_avatar[:-4]}0000"
    assert client.patch(ME, {"avatarUrl": tampered}, format="json").status_code == 400
