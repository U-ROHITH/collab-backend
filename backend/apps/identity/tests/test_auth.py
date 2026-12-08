from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.identity import providers
from apps.identity.models import OtpChallenge, User, UserStatus

pytestmark = pytest.mark.django_db


@pytest.fixture
def sent_codes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    codes: list[str] = []
    monkeypatch.setattr(providers, "send_sms_otp", lambda _dest, code: codes.append(code))
    monkeypatch.setattr(providers, "send_email_otp", lambda _dest, code: codes.append(code))
    return codes


def _request(client: APIClient, destination: str = "98765 43210", channel: str = "sms", purpose: str = "login") -> Any:
    # Sign-in flow. Omitting purpose means "sign-up" (409 USER_EXISTS for existing accounts) since 9c4fd30.
    body = {"channel": channel, "destination": destination, "purpose": purpose}
    return client.post("/v1/auth/otp/request/", body, format="json")


def _login(client: APIClient, sent_codes: list[str], destination: str = "9876543210") -> dict[str, Any]:
    challenge = _request(client, destination).json()["data"]["challengeId"]
    resp = client.post("/v1/auth/otp/verify/", {"challengeId": challenge, "code": sent_codes[-1]}, format="json")
    assert resp.status_code == 200, resp.json()
    return resp.json()["data"]


def test_otp_login_creates_user_and_returns_tokens(anon: APIClient, sent_codes: list[str]) -> None:
    data = _login(anon, sent_codes)
    assert data["access"] and data["refresh"]
    assert data["user"]["phone"] == "+919876543210"
    assert data["user"]["needsOnboarding"] is True
    # code stored only as a hash
    assert sent_codes[-1] not in OtpChallenge.objects.get().code_hash


def test_envelope_shape_and_request_id(anon: APIClient, sent_codes: list[str]) -> None:
    resp = _request(anon)
    body = resp.json()
    assert resp.status_code == 202
    assert set(body) == {"success", "data", "error", "meta"} and body["success"] is True
    assert resp["X-Request-ID"]


def test_invalid_phone_rejected(anon: APIClient, sent_codes: list[str]) -> None:
    resp = _request(anon, "12345")
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "INVALID_PHONE"


def test_unknown_fields_rejected(anon: APIClient) -> None:
    resp = anon.post(
        "/v1/auth/otp/request/", {"channel": "sms", "destination": "9876543210", "role": "admin"}, format="json"
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "role" in resp.json()["error"]["details"]


def test_wrong_code_counts_attempts_and_locks(anon: APIClient, sent_codes: list[str]) -> None:
    challenge_id = _request(anon).json()["data"]["challengeId"]
    wrong = "000000" if sent_codes[-1] != "000000" else "111111"
    for _ in range(5):
        r = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge_id, "code": wrong}, format="json")
        assert r.status_code == 400 and r.json()["error"]["code"] == "OTP_INVALID"
    assert OtpChallenge.objects.get(pk=challenge_id).attempts == 5
    # even the right code is refused once locked
    r = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge_id, "code": sent_codes[-1]}, format="json")
    assert r.status_code == 400


def test_code_is_single_use_and_expires(anon: APIClient, sent_codes: list[str]) -> None:
    challenge_id = _request(anon).json()["data"]["challengeId"]
    ok = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge_id, "code": sent_codes[-1]}, format="json")
    assert ok.status_code == 200
    again = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge_id, "code": sent_codes[-1]}, format="json")
    assert again.status_code == 400

    challenge_id = _request(anon).json()["data"]["challengeId"]
    OtpChallenge.objects.filter(pk=challenge_id).update(expires_at=timezone.now() - timedelta(seconds=1))
    expired = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge_id, "code": sent_codes[-1]}, format="json")
    assert expired.status_code == 400


def test_new_code_invalidates_previous(anon: APIClient, sent_codes: list[str]) -> None:
    first = _request(anon).json()["data"]["challengeId"]
    first_code = sent_codes[-1]
    _request(anon)
    r = anon.post("/v1/auth/otp/verify/", {"challengeId": first, "code": first_code}, format="json")
    assert r.status_code == 400


def test_per_destination_hourly_limit(anon: APIClient, sent_codes: list[str]) -> None:
    from django.test import override_settings

    with override_settings(OTP_RATE_LIMIT_ENABLED=True, OTP_MAX_PER_DESTINATION_PER_HOUR=5):
        for _ in range(5):
            assert _request(anon).status_code == 202
        r = _request(anon)
        assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_signup_complete_sets_role_once_and_never_admin(anon: APIClient, sent_codes: list[str]) -> None:
    tokens = _login(anon, sent_codes)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

    admin_try = client.post("/v1/auth/signup/complete/", {"role": "admin", "fullName": "X"}, format="json")
    assert admin_try.status_code == 400

    ok = client.post("/v1/auth/signup/complete/", {"role": "creator", "fullName": "Ananya"}, format="json")
    assert ok.status_code == 201 and ok.json()["data"]["role"] == "creator"
    assert ok.json()["data"]["profileId"]

    again = client.post("/v1/auth/signup/complete/", {"role": "brand", "fullName": "Ananya"}, format="json")
    assert again.status_code == 409 and again.json()["error"]["code"] == "SIGNUP_ALREADY_COMPLETE"


def test_suspended_user_is_locked_out_immediately(anon: APIClient, sent_codes: list[str]) -> None:
    tokens = _login(anon, sent_codes)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert client.get("/v1/auth/me/").status_code == 200
    User.objects.update(status=UserStatus.SUSPENDED)
    assert client.get("/v1/auth/me/").status_code in (401, 403)


def test_refresh_rotation_and_logout(anon: APIClient, sent_codes: list[str]) -> None:
    tokens = _login(anon, sent_codes)
    r1 = anon.post("/v1/auth/token/refresh/", {"refresh": tokens["refresh"]}, format="json")
    assert r1.status_code == 200
    new_refresh = r1.json()["data"]["refresh"]
    # old refresh token is blacklisted after rotation
    assert anon.post("/v1/auth/token/refresh/", {"refresh": tokens["refresh"]}, format="json").status_code == 401

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {r1.json()['data']['access']}")
    assert client.post("/v1/auth/logout/", {"refresh": new_refresh}, format="json").status_code == 204
    assert anon.post("/v1/auth/token/refresh/", {"refresh": new_refresh}, format="json").status_code == 401


def test_unauthenticated_and_garbage_tokens(anon: APIClient) -> None:
    assert anon.get("/v1/auth/me/").status_code == 401
    anon.credentials(HTTP_AUTHORIZATION="Bearer not.a.jwt")
    r = anon.get("/v1/auth/me/")
    assert r.status_code == 401 and r.json()["success"] is False


# --- test accounts with a fixed code (for QA / app-store review) ---------------------------------

TEST_PHONE = "+916302624130"


@pytest.fixture
def test_accounts(settings: Any) -> None:
    settings.OTP_TEST_ACCOUNTS = [TEST_PHONE, "qa@example.com"]
    settings.OTP_TEST_CODE = "482913"


def test_test_account_signs_in_with_fixed_code(anon: APIClient, sent_codes: list[str], test_accounts: None) -> None:
    challenge = _request(anon, "63026 24130").json()["data"]["challengeId"]
    assert sent_codes == []  # no SMS sent
    resp = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge, "code": "482913"}, format="json")
    assert resp.status_code == 200 and resp.json()["data"]["user"]["phone"] == TEST_PHONE


def test_test_account_email_and_wrong_code(anon: APIClient, sent_codes: list[str], test_accounts: None) -> None:
    challenge = _request(anon, "QA@example.com", channel="email").json()["data"]["challengeId"]
    bad = anon.post("/v1/auth/otp/verify/", {"challengeId": challenge, "code": "000000"}, format="json")
    assert bad.status_code == 400 and sent_codes == []


def test_test_account_skips_hourly_limit(anon: APIClient, sent_codes: list[str], test_accounts: None) -> None:
    for _ in range(8):
        assert _request(anon, TEST_PHONE).status_code == 202


def test_other_numbers_still_get_real_codes(anon: APIClient, sent_codes: list[str], test_accounts: None) -> None:
    _request(anon, "9876543210")
    assert len(sent_codes) == 1


def test_no_fixed_code_without_both_settings(anon: APIClient, sent_codes: list[str], settings: Any) -> None:
    settings.OTP_TEST_ACCOUNTS = [TEST_PHONE]
    settings.OTP_TEST_CODE = ""
    _request(anon, TEST_PHONE)
    assert len(sent_codes) == 1  # falls back to a real SMS


def test_register_without_phone_succeeds_for_multiple_users(anon: APIClient) -> None:
    payload = {
        "email": "rakeshkurapati0318@gmail.com",
        "password": "Lucky0318?",
        "confirmPassword": "Lucky0318?",
        "role": "creator",
        "fullName": "Lucky",
        "displayName": "Lucky Creates",
    }
    r1 = anon.post("/v1/auth/register/", payload, format="json")
    assert r1.status_code == 201, r1.json()
    d1 = r1.json()["data"]
    assert d1["access"] and d1["refresh"]
    assert d1["user"]["email"] == "rakeshkurapati0318@gmail.com"
    assert d1["user"]["phone"] is None

    # Second phoneless user (with blank/null phone) must also succeed without unique phone collision
    r2 = anon.post(
        "/v1/auth/register/",
        {**payload, "email": "second.phoneless@example.com", "phone": ""},
        format="json",
    )
    assert r2.status_code == 201, r2.json()
    assert r2.json()["data"]["user"]["phone"] is None

    r3 = anon.post(
        "/v1/auth/register/",
        {**payload, "email": "third.phoneless@example.com", "phone": None},
        format="json",
    )
    assert r3.status_code == 201, r3.json()
    assert r3.json()["data"]["user"]["phone"] is None


def test_register_with_valid_and_invalid_phone(anon: APIClient) -> None:
    base = {
        "email": "validphone@example.com",
        "password": "Lucky0318?",
        "confirmPassword": "Lucky0318?",
        "role": "brand",
        "fullName": "Asha Nair",
    }
    ok_resp = anon.post("/v1/auth/register/", {**base, "phone": "98765 43210"}, format="json")
    assert ok_resp.status_code == 201, ok_resp.json()
    assert ok_resp.json()["data"]["user"]["phone"] == "+919876543210"

    bad_resp = anon.post(
        "/v1/auth/register/",
        {**base, "email": "invalidphone@example.com", "phone": "12345"},
        format="json",
    )
    assert bad_resp.status_code == 400, bad_resp.json()
    body = bad_resp.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "phone" in body["error"]["details"]
