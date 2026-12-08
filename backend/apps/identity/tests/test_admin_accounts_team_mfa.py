"""Super admin work list: create accounts (2), delete guard (3), team + authenticator setup (4), masked reset (1.4)."""

from typing import Any
from unittest import mock

import pytest
from django.test import override_settings
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.test import APIClient

from apps.identity.admin_accounts import make_invite_token, mask_destination
from apps.identity.models import AdminRole, AuditLog, DeletedIdentity, Role, User
from apps.identity.tests.test_admin_auth import _make_admin, _totp_code
from apps.identity.tests.test_admin_slice4 import _make_admin_client
from apps.kyc.models import KycProfile, KycStatus

pytestmark = pytest.mark.django_db

CREATE = "/v1/admin/users/"


def _payload(**over: Any) -> dict[str, Any]:
    body = {
        "accountType": "creator",
        "fullName": "Manoj Kumar",
        "email": "manoj@domain.in",
        "phone": "+91 98765 43210",
        "sendInvite": True,
        "reason": "Onboarding call",
        "note": "Met at expo",
    }
    body.update(over)
    return body


# --- 1.4 -------------------------------------------------------------------------------------------


def test_mask_destination() -> None:
    assert mask_destination("manoj@domain.in") == "ma•••@domain.in"
    assert mask_destination("+919876543210") == "+91•••••3210"
    assert mask_destination(None) is None


def test_password_reset_masks_destination_and_audits_reason(creator: APIClient) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    User.objects.filter(pk=creator.user.pk).update(email="manoj@domain.in")
    r = adm.post(
        f"/v1/admin/users/{creator.user.id}/password-reset/", {"reason": "locked out", "note": "call"}, format="json"
    )
    assert r.status_code == 200, r.json()
    data = r.json()["data"]
    assert data["sentTo"] == "ma•••@domain.in"
    assert data["expiresAt"]
    entry = AuditLog.objects.filter(action="account.password_reset").latest("created_at")
    assert entry.metadata["reason"] == "locked out" and entry.metadata["note"] == "call"
    assert "manoj@domain.in" not in str(entry.metadata)


# --- 2. Create -------------------------------------------------------------------------------------


@mock.patch("apps.identity.providers.send_email_message", return_value=True)
def test_create_creator_with_invite(send: mock.Mock) -> None:
    adm, admin = _make_admin_client(AdminRole.SUPER_ADMIN)
    r = adm.post(CREATE, _payload(), format="json")
    assert r.status_code == 201, r.json()
    data = r.json()["data"]
    user = User.objects.get(pk=data["userId"])
    assert data["profileId"] == str(user.creator.pk)
    assert data["accountType"] == "creator" and data["email"] == "manoj@domain.in"
    assert data["inviteSentTo"] == "ma•••@domain.in" and data["inviteExpiresAt"]
    assert user.role == Role.CREATOR and user.phone == "+919876543210"
    assert not user.has_usable_password() and not user.must_change_password
    assert not KycProfile.objects.filter(user=user, status=KycStatus.VERIFIED).exists()
    send.assert_called_once()
    assert "set-password?token=" in send.call_args.args[2]

    entry = AuditLog.objects.get(action="account.create")
    assert entry.actor_id == admin.pk and entry.entity_id == str(user.pk)
    assert entry.metadata["accountType"] == "creator"
    assert entry.metadata["reason"] == "Onboarding call" and entry.metadata["note"] == "Met at expo"


@mock.patch("apps.identity.providers.send_email_message", return_value=True)
def test_invite_link_sets_password_once(send: mock.Mock, anon: APIClient) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    adm.post(CREATE, _payload(), format="json")
    user = User.objects.get(email="manoj@domain.in")
    token = make_invite_token(user)
    body = {"token": token, "password": "Brand-new-pass-91", "confirmPassword": "Brand-new-pass-91"}
    r = anon.post("/v1/auth/password/set/", body, format="json")
    assert r.status_code == 200, r.json()
    assert r.json()["data"]["access"]
    again = anon.post("/v1/auth/password/set/", body, format="json")
    assert again.status_code in (400, 422) and again.json()["error"]["code"] == "INVITE_INVALID"


@override_settings(ACCOUNT_INVITE_TTL_HOURS=0)
@mock.patch("apps.identity.providers.send_email_message", return_value=True)
def test_invite_link_expires(send: mock.Mock, anon: APIClient) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    adm.post(CREATE, _payload(), format="json")
    token = make_invite_token(User.objects.get(email="manoj@domain.in"))
    import time

    time.sleep(1)
    r = anon.post(
        "/v1/auth/password/set/",
        {"token": token, "password": "Xy-pass-12345", "confirmPassword": "Xy-pass-12345"},
        format="json",
    )
    assert r.json()["error"]["code"] == "INVITE_INVALID"


@mock.patch("apps.identity.providers.send_email_message", return_value=True)
def test_create_brand_with_password_forces_change(send: mock.Mock, anon: APIClient) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    secret = "Temp-pass-4821"
    with mock.patch("apps.identity.admin_accounts.logger") as log:
        r = adm.post(
            CREATE,
            _payload(accountType="brand", brandName="Nimbu Foods", sendInvite=False, password=secret, phone=""),
            format="json",
        )
    assert r.status_code == 201, r.json()
    data = r.json()["data"]
    assert data["inviteSentTo"] is None and data["inviteExpiresAt"] is None
    send.assert_not_called()
    assert secret not in str(log.mock_calls)
    assert secret not in str(list(AuditLog.objects.values_list("metadata", flat=True)))

    user = User.objects.get(pk=data["userId"])
    assert user.brand.name == "Nimbu Foods" and user.brand.contact_name == "Manoj Kumar"
    assert data["profileId"] == str(user.brand.pk)
    assert user.must_change_password

    login = anon.post("/v1/auth/login/", {"identifier": "manoj@domain.in", "password": secret}, format="json")
    assert login.status_code == 200
    assert login.json()["data"]["user"]["mustChangePassword"] is True
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['data']['access']}")
    blocked = client.get("/v1/brands/me/")
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"
    assert client.get("/v1/auth/me/").status_code == 200
    changed = client.post(
        "/v1/auth/password/change/",
        {"currentPassword": secret, "password": "Own-pass-90210", "confirmPassword": "Own-pass-90210"},
        format="json",
    )
    assert changed.status_code == 200, changed.json()
    fresh = APIClient()
    fresh.credentials(HTTP_AUTHORIZATION=f"Bearer {changed.json()['data']['access']}")
    assert fresh.get("/v1/brands/me/").status_code == 200


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"accountType": "admin"}, "accountType"),
        ({"fullName": ""}, "fullName"),
        ({"email": "nope"}, "email"),
        ({"phone": "12345"}, "phone"),
        ({"accountType": "brand"}, "brandName"),
        ({"sendInvite": False}, "password"),
        ({"sendInvite": False, "password": "short"}, "password"),
        ({"sendInvite": True, "password": "Long-enough-pw1"}, "password"),
    ],
)
def test_create_validation_errors(over: dict[str, Any], field: str) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    r = adm.post(CREATE, _payload(**over), format="json")
    assert r.status_code == 400, r.json()
    assert field in r.json()["error"]["details"]


@pytest.mark.parametrize("role", [AdminRole.TRUST_SAFETY, AdminRole.FINANCE])
def test_create_requires_super_admin(role: str, creator: APIClient) -> None:
    adm, _ = _make_admin_client(role)
    assert adm.post(CREATE, _payload(), format="json").status_code == 403
    assert creator.post(CREATE, _payload(), format="json").status_code == 403


@mock.patch("apps.identity.providers.send_email_message", return_value=True)
def test_create_conflicts_on_existing_and_deleted_identity(send: mock.Mock, make_creator: Any) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    existing = make_creator()
    User.objects.filter(pk=existing.user.pk).update(email="taken@domain.in")
    r = adm.post(CREATE, _payload(email="TAKEN@domain.in"), format="json")
    assert r.status_code == 409 and "email" in r.json()["error"]["details"]
    r = adm.post(CREATE, _payload(email="new@domain.in", phone=existing.user.phone), format="json")
    assert r.status_code == 409 and "phone" in r.json()["error"]["details"]

    gone = make_creator()
    User.objects.filter(pk=gone.user.pk).update(email="gone@domain.in")
    phone = gone.user.phone
    assert adm.delete(f"/v1/admin/users/{gone.user.id}/", {"reason": "requested"}, format="json").status_code == 204
    assert DeletedIdentity.objects.count() == 2
    r = adm.post(CREATE, _payload(email="gone@domain.in", phone=""), format="json")
    assert r.status_code == 409 and "email" in r.json()["error"]["details"]
    r = adm.post(CREATE, _payload(email="fresh@domain.in", phone=phone), format="json")
    assert r.status_code == 409 and "phone" in r.json()["error"]["details"]


# --- 3. Delete guard -------------------------------------------------------------------------------


def test_delete_refuses_admin_accounts() -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    other, _ = _make_admin(email="ops@linkloom.test", admin_role=AdminRole.FINANCE)
    r = adm.delete(f"/v1/admin/users/{other.id}/", {"reason": "cleanup"}, format="json")
    assert r.status_code == 403
    assert User.objects.filter(pk=other.pk).exists()


# --- 4. Team + authenticator -----------------------------------------------------------------------


def test_team_list() -> None:
    adm, me = _make_admin_client(AdminRole.SUPER_ADMIN)
    _make_admin(email="admin2@linkloom.test", admin_role=AdminRole.TRUST_SAFETY)
    _make_admin(email="admin3@linkloom.test", with_totp=False)
    r = adm.get("/v1/admin/team/")
    assert r.status_code == 200
    rows = {row["email"]: row for row in r.json()["data"]}
    assert set(rows) == {me.email, "admin2@linkloom.test", "admin3@linkloom.test"}
    assert set(rows["admin2@linkloom.test"]) >= {"id", "name", "email", "adminRole", "mfaEnabled", "lastLoginAt"}
    assert rows["admin2@linkloom.test"]["mfaEnabled"] is True
    assert rows["admin3@linkloom.test"]["mfaEnabled"] is False


def test_login_without_authenticator_requires_setup_and_never_creates_hidden_device(anon: APIClient) -> None:
    user, _ = _make_admin(email="new@linkloom.test", password="Admin-pass-1234", with_totp=False)
    r = anon.post("/v1/admin/auth/login/", {"email": user.email, "password": "Admin-pass-1234"}, format="json")
    assert r.status_code == 200
    body = r.json()["data"]
    assert body["mfaRequired"] is True and body["mfaSetupRequired"] is True
    assert not TOTPDevice.objects.filter(user=user).exists()
    token = body["mfaToken"]

    blocked = anon.post("/v1/admin/auth/mfa/verify/", {"mfaToken": token, "code": "123456"}, format="json")
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "MFA_SETUP_REQUIRED"

    setup = anon.post("/v1/admin/auth/mfa/setup/", {"mfaToken": token}, format="json")
    assert setup.status_code == 200
    assert setup.json()["data"]["otpauthUrl"].startswith("otpauth://totp/Linkloom%20Admin")
    device = TOTPDevice.objects.get(user=user, confirmed=False)

    bad = anon.post("/v1/admin/auth/mfa/setup/confirm/", {"mfaToken": token, "code": "000000"}, format="json")
    assert bad.status_code == 400 or bad.json()["error"]["code"] == "OTP_INVALID"
    ok = anon.post("/v1/admin/auth/mfa/setup/confirm/", {"mfaToken": token, "code": _totp_code(device)}, format="json")
    assert ok.status_code == 200, ok.json()
    assert ok.json()["data"]["access"]
    assert TOTPDevice.objects.get(user=user).confirmed
    user.refresh_from_db()
    assert user.last_login is not None
    again = anon.post("/v1/admin/auth/mfa/setup/", {"mfaToken": token}, format="json")
    assert again.status_code == 409


def test_admin_resets_own_authenticator() -> None:
    user, old = _make_admin(email="mover@linkloom.test", password="Admin-pass-1234")
    from apps.identity.services import issue_admin_tokens

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(user).access}")
    wrong = client.post("/v1/admin/auth/mfa/reset/", {"password": "nope-nope", "code": _totp_code(old)}, format="json")
    assert wrong.status_code == 401
    body = {"password": "Admin-pass-1234", "code": _totp_code(old)}
    r = client.post("/v1/admin/auth/mfa/reset/", body, format="json")
    assert r.status_code == 200, r.json()
    new = TOTPDevice.objects.get(user=user, confirmed=False)
    assert TOTPDevice.objects.filter(pk=old.pk).exists()  # old keeps working until confirmed
    done = client.post("/v1/admin/auth/mfa/reset/confirm/", {"code": _totp_code(new)}, format="json")
    assert done.status_code == 200
    assert list(TOTPDevice.objects.filter(user=user).values_list("pk", flat=True)) == [new.pk]
    assert AuditLog.objects.filter(action="admin.mfa_reset", entity_id=str(user.pk)).exists()


def test_super_admin_clears_another_admins_authenticator() -> None:
    adm, me = _make_admin_client(AdminRole.SUPER_ADMIN)
    other, _ = _make_admin(email="lost@linkloom.test", admin_role=AdminRole.TRUST_SAFETY)
    assert adm.post(f"/v1/admin/team/{other.id}/mfa/reset/", {}, format="json").status_code == 400
    r = adm.post(f"/v1/admin/team/{other.id}/mfa/reset/", {"reason": "lost phone"}, format="json")
    assert r.status_code == 200
    assert not TOTPDevice.objects.filter(user=other).exists()
    assert adm.post(f"/v1/admin/team/{me.id}/mfa/reset/", {"reason": "self"}, format="json").status_code == 403
    ts, _ = _make_admin_client(AdminRole.TRUST_SAFETY)
    assert ts.post(f"/v1/admin/team/{other.id}/mfa/reset/", {"reason": "nope"}, format="json").status_code == 403


# --- 5. Dashboard ----------------------------------------------------------------------------------


def test_dashboard_headline(make_creator: Any, make_brand: Any) -> None:
    from apps.orders.models import Order, OrderStatus
    from apps.orders.phases import mark_started

    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    make_creator()
    c2 = make_creator()
    User.objects.filter(pk=c2.user.pk).update(status="suspended")
    make_brand(kyc=False)
    make_brand()
    data = adm.get("/v1/admin/system/dashboard/").json()["data"]
    assert data["creators"] == {"active": 1, "suspended": 1}
    assert data["brands"] == {"active": 2, "suspended": 0, "unverified": 1}
    assert set(data["ordersByPhase"]) == {"funded", "in_progress", "submitted", "revision", "approved", "disputed"}
    assert data["liveOrders"] == 0 and data["escrowHeld"] == 0
    assert data["commissionPct"] == 10.0 and data["gatewayPct"] == 2.0

    order = Order(status=OrderStatus.FUNDED, started_at=None)
    order.pk = None
    mark_started(order)
    assert order.started_at is not None


_ATTACKER = {"newPassword": "Attacker-pass-91", "confirmPassword": "Attacker-pass-91"}


@pytest.mark.parametrize("body", [{"reason": "r"}, _ATTACKER])
def test_admin_cannot_reset_another_admins_password(body: dict[str, Any], anon: APIClient) -> None:
    """Security: a reset admin password + first-time authenticator setup would be a full takeover of that admin."""
    ts, _ = _make_admin_client(AdminRole.TRUST_SAFETY)
    victim, _ = _make_admin(email="boss@linkloom.test", password="Original-pass-123", with_totp=False)
    r = ts.post(f"/v1/admin/users/{victim.id}/password-reset/", body, format="json")
    assert r.status_code == 403 and r.json()["error"]["code"] == "ADMIN_ACCOUNT_PROTECTED"
    victim.refresh_from_db()
    assert victim.check_password("Original-pass-123")
    login = anon.post("/v1/admin/auth/login/", {"email": victim.email, "password": "Attacker-pass-91"}, format="json")
    assert login.status_code == 401


def test_category_slugs_unique_on_create_and_rename() -> None:
    """Slug picking is one query, and a rename onto a taken slug gets a suffix instead of a 500."""
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    url = "/v1/admin/users/categories/"
    slugs = [
        adm.post(url, {"name": n}, format="json").json()["data"]["slug"]
        for n in ("Food Drink", "Food-Drink!", "food drink?")
    ]
    assert slugs == ["food-drink", "food-drink-1", "food-drink-2"]
    other = adm.post(url, {"name": "Travel"}, format="json").json()["data"]
    r = adm.patch(f"{url}{other['id']}/", {"name": "Food & Drink"}, format="json")
    assert r.status_code == 200 and r.json()["data"]["slug"] == "food-drink-3"


def test_admin_ticket_search_by_subject_brand_and_number(make_brand: Any) -> None:
    """Search used a non-existent `user__brands` relation, so any ?q= answered 500."""
    from apps.support.services import create_ticket

    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    brand = make_brand(name="Zesty Labs")
    t = create_ticket(user=brand.user, topic="other", subject="Refund please", message="hi")
    for q in ("Refund", "zesty", f"LL-{t.number}", str(t.number)):
        r = adm.get(f"/v1/admin/support/tickets/?q={q}")
        assert r.status_code == 200, q
        assert [x["id"] for x in r.json()["data"]] == [str(t.id)], q
    assert adm.get("/v1/admin/support/tickets/?q=nomatch").json()["data"] == []


@pytest.mark.parametrize(
    ("type_", "kind"),
    [
        ("verification_submitted", "verify"),
        ("kyc_reminder", "verify"),
        ("report_actioned", "report"),
        ("dispute_opened", "dispute"),
        ("new_bid", "bids"),
        ("bid_selected", "bids"),
        ("payment_claim_submitted", "payment"),
        ("payout_sent", "payment"),
        ("withdrawal_requested", "payment"),
        ("campaign_submitted", "campaign"),
        ("support_new", "support"),
        ("account_suspended", "audit"),
    ],
)
def test_notification_kind_categories(type_: str, kind: str) -> None:
    from apps.notifications.admin_views import notification_kind

    assert notification_kind(type_) == kind
