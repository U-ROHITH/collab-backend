from datetime import date
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.crypto import encrypt
from apps.identity.models import AdminRole, AuditLog, Role, User
from apps.identity.services import issue_admin_tokens
from apps.kyc.models import (
    IdType,
    KycProfile,
    KycStatus,
    VerificationKind,
    VerificationRequest,
    VerificationStatus,
)
from apps.notifications.models import Notification
from apps.uploads.models import Upload, UploadKind, UploadStatus

pytestmark = pytest.mark.django_db


def _make_admin_client(role: str = AdminRole.TRUST_SAFETY) -> tuple[APIClient, User]:
    admin = User.objects.create_user(
        email=f"admin_{role}@linkloom.test",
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


def _populate_kyc(user: User, pan: str = "ABCDE1234F", name: str = "Test User") -> KycProfile:
    import uuid

    up = Upload.objects.create(
        owner=user,
        kind=UploadKind.KYC_DOCUMENT,
        status=UploadStatus.READY,
        declared_content_type="application/pdf",
        declared_size=1024,
        staging_key=f"staging/kyc/{user.id}/{uuid.uuid4()}.pdf",
        bucket="private",
        storage_key=f"kyc/{user.id}/id.pdf",
        content_type="application/pdf",
        size_bytes=1024,
    )
    kyc, _ = KycProfile.objects.get_or_create(user=user)
    kyc.pan_name = name
    kyc.pan_last4 = pan[-4:]
    kyc.pan_ciphertext = encrypt(pan, context=f"kyc.pan:{user.pk}")
    kyc.id_type = IdType.AADHAAR
    kyc.id_document = up
    kyc.bank_holder_name = name
    kyc.bank_account_last4 = "4321"
    kyc.bank_account_ciphertext = encrypt("123456784321", context=f"kyc.bank:{user.pk}")
    kyc.bank_ifsc = "HDFC0001234"
    kyc.status = KycStatus.IN_PROGRESS
    kyc.save()
    return kyc


def test_creator_kyc_submit_creates_verification_record_and_sla(creator: APIClient) -> None:
    c_user = creator.user
    _make_admin_client(role=AdminRole.SUPER_ADMIN)  # to receive notification

    c_user.creator.dob = date(1995, 6, 15)
    c_user.creator.save()
    _populate_kyc(c_user, pan="ABCDE1234F", name=c_user.full_name)

    resp = creator.post("/v1/kyc/submit/")
    assert resp.status_code == 200, resp.json()
    assert resp.json()["data"]["status"] == "pending"

    vr = VerificationRequest.objects.filter(user=c_user).first()
    assert vr is not None
    assert vr.kind == VerificationKind.CREATOR
    assert vr.status == VerificationStatus.PENDING
    assert vr.sla_due_at > vr.submitted_at
    # Creator SLA is ~24 hours
    diff_hours = (vr.sla_due_at - vr.submitted_at).total_seconds() / 3600
    assert 23.9 <= diff_hours <= 24.1

    # Checks verify age 18+ passed
    age_check = next((c for c in vr.checks if c["key"] == "age_18_plus"), None)
    assert age_check is not None
    assert age_check["result"] == "pass"
    assert age_check["blocking"] is False

    # Check notification sent to admin
    notif = Notification.objects.filter(type="verification_submitted").first()
    assert notif is not None
    assert notif.data["verificationId"] == str(vr.id)


def test_brand_kyc_submit_creates_verification_record_and_sla(brand: APIClient) -> None:
    b_user = brand.user
    b = b_user.brand
    b.gstin = "27AABCB1234F1Z5"
    b.company_pan = "AABCB1234F"
    b.billing_address = {"email": "hello@nimbufoods.com"}
    b.save()

    _populate_kyc(b_user, pan="AABCB1234F", name=b_user.full_name)

    resp = brand.post("/v1/kyc/submit/")
    assert resp.status_code == 200, resp.json()

    vr = VerificationRequest.objects.filter(user=b_user).first()
    assert vr is not None
    assert vr.kind == VerificationKind.BRAND
    # Brand SLA is ~48 hours
    diff_hours = (vr.sla_due_at - vr.submitted_at).total_seconds() / 3600
    assert 47.9 <= diff_hours <= 48.1

    # GSTIN PAN check
    gstin_check = next((c for c in vr.checks if c["key"] == "gstin_pan_match"), None)
    assert gstin_check is not None
    assert gstin_check["result"] == "pass"

    # Business email domain check
    email_check = next((c for c in vr.checks if c["key"] == "business_email_domain"), None)
    assert email_check is not None
    assert email_check["result"] == "pass"


def test_brand_extra_verification_fields_get_and_patch(brand: APIClient) -> None:
    # 1. Invalid PAN rejected
    bad_pan = brand.patch("/v1/brands/me/", {"companyPan": "INVALID"}, format="json")
    assert bad_pan.status_code == 400
    assert "companyPan" in bad_pan.json()["error"]["details"]

    # 2. Invalid CIN rejected
    bad_cin = brand.patch("/v1/brands/me/", {"cin": "12345"}, format="json")
    assert bad_cin.status_code == 400
    assert "cin" in bad_cin.json()["error"]["details"]

    # 3. Valid patch
    patch_resp = brand.patch(
        "/v1/brands/me/",
        {
            "companyPan": "AABCB1234F",
            "cin": "U12345MH2020PTC123456",
            "gstinStatus": "active",
            "regVerified": True,
            "signatoryName": "Anita Sharma",
            "signatoryDesignation": "Director",
            "billingEmail": "billing@nimbu.in",
        },
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()
    data = patch_resp.json()["data"]
    # Check masking of company PAN
    assert data["companyPan"] == "XXXXXX234F"
    assert data["cin"] == "U12345MH2020PTC123456"
    assert data["gstinStatus"] == "active"
    assert data["regVerified"] is True
    assert data["signatoryName"] == "Anita Sharma"
    assert data["signatoryDesignation"] == "Director"
    assert data["billingEmail"] == "billing@nimbu.in"

    # 4. Check GET /v1/brands/me/
    get_resp = brand.get("/v1/brands/me/")
    assert get_resp.status_code == 200
    assert get_resp.json()["data"]["companyPan"] == "XXXXXX234F"


def test_admin_verifications_list_filtering_and_counts(creator: APIClient, brand: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    # Submit KYC for creator and brand
    _populate_kyc(creator.user)
    _populate_kyc(brand.user)
    creator.post("/v1/kyc/submit/")
    brand.post("/v1/kyc/submit/")

    # List all
    r = admin_client.get("/v1/admin/verifications/")
    assert r.status_code == 200, r.json()
    res = r.json()
    assert res["success"] is True
    assert len(res["data"]) == 2
    by_kind = {item["kind"]: item for item in res["data"]}
    assert by_kind["creator"]["userId"] == str(creator.user.id)
    assert by_kind["creator"]["account"] == str(creator.user.creator.id)
    assert by_kind["creator"]["requestedItems"] == []
    assert by_kind["brand"]["userId"] == str(brand.user.id)
    assert by_kind["brand"]["account"] == str(brand.user.brand.id)
    assert by_kind["brand"]["requestedItems"] == []
    counts = res["meta"]["counts"]
    assert counts["total"] == 2
    assert counts["pending"] == 2
    assert counts["creator"] == 1
    assert counts["brand"] == 1

    # Filter by kind
    r_creator = admin_client.get("/v1/admin/verifications/?kind=creator")
    assert r_creator.status_code == 200
    assert len(r_creator.json()["data"]) == 1
    assert r_creator.json()["data"][0]["kind"] == "creator"


def test_admin_verifications_detail_view(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")

    vr = VerificationRequest.objects.get(user=creator.user)
    r = admin_client.get(f"/v1/admin/verifications/{vr.id}/")
    assert r.status_code == 200, r.json()
    data = r.json()["data"]
    assert data["id"] == str(vr.id)
    assert data["kind"] == "creator"
    assert data["requestedItems"] == []
    assert data["submittedAt"] is not None
    assert data["kyc"]["submittedAt"] is not None
    assert data["kyc"]["pan"]["masked"] == "XXXXXX234F"
    assert data["kyc"]["pan"]["nameOnPan"] == "Test User"
    assert data["kyc"]["idDocument"]["idType"] == "aadhaar"
    assert data["kyc"]["idDocument"]["uploadId"] is not None
    assert data["kyc"]["bank"]["masked"] == "XXXXXX4321"
    assert data["kyc"]["bank"]["accountLast4"] == "4321"
    assert data["kyc"]["bank"]["accountHolderName"] == "Test User"
    assert data["kyc"]["bank"]["ifsc"] == "HDFC0001234"
    assert data["kyc"]["steps"]["pan"]["done"] is True
    assert data["kyc"]["steps"]["id"]["done"] is True
    assert data["kyc"]["steps"]["bank"]["done"] is True
    assert len(data["checks"]) > 0


def test_admin_verification_approve_success_and_side_effects(creator: APIClient) -> None:
    admin_client, admin_user = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator.user.creator.dob = date(1998, 1, 1)
    creator.user.creator.approval_status = "pending"
    creator.user.creator.save()

    _populate_kyc(creator.user, name=creator.user.full_name)
    creator.post("/v1/kyc/submit/")

    vr = VerificationRequest.objects.get(user=creator.user)
    resp = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert resp.status_code == 200, resp.json()
    data = resp.json()["data"]
    assert data["verification"]["status"] == "approved"
    assert "audit" in data and data["audit"]["hash"]

    # Verify KycProfile is VERIFIED
    vr.refresh_from_db()
    assert vr.status == VerificationStatus.APPROVED
    assert vr.kyc_profile.status == KycStatus.VERIFIED

    # Verify creator is approved
    creator.user.creator.refresh_from_db()
    assert creator.user.creator.approval_status == "approved"

    # Verify audit log was recorded
    audit_log = AuditLog.objects.filter(actor=admin_user, action="verification.approve").first()
    assert audit_log is not None
    assert audit_log.target == f"verification:{vr.id}"

    # Verify notification sent to user
    notif = Notification.objects.filter(user=creator.user, type="kyc_verified").first()
    assert notif is not None


def test_admin_verification_approve_refused_when_blocking_check_fails(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    # Underage creator (born 2 years ago)
    creator.user.creator.dob = date(timezone.now().year - 2, 1, 1)
    creator.user.creator.save()

    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")

    vr = VerificationRequest.objects.get(user=creator.user)
    resp = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "VERIFICATION_BLOCKED"

    vr.refresh_from_db()
    assert vr.status == VerificationStatus.PENDING


def test_admin_verification_reject_requires_reason_and_notifies(creator: APIClient) -> None:
    admin_client, admin_user = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    # 1. Missing or too short reason
    r_bad = admin_client.post(f"/v1/admin/verifications/{vr.id}/reject/", {"reason": "no"}, format="json")
    assert r_bad.status_code == 400

    # 2. Valid reject
    r_ok = admin_client.post(
        f"/v1/admin/verifications/{vr.id}/reject/",
        {"reason": "Document blurred and illegible", "note": "Checked aadhaar back"},
        format="json",
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["data"]["verification"]["status"] == "rejected"

    vr.refresh_from_db()
    assert vr.status == VerificationStatus.REJECTED
    assert vr.kyc_profile.status == KycStatus.REJECTED
    assert vr.kyc_profile.rejection_reason == "Document blurred and illegible"

    # Notification sent
    notif = Notification.objects.filter(user=creator.user, type="kyc_rejected").first()
    assert notif is not None
    assert notif.data["reason"] == "Document blurred and illegible"


def test_admin_verification_request_info_sets_rejected_reopens_steps_and_resubmits(creator: APIClient) -> None:
    admin_client, _admin_user = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    # Invalid step key rejected with 400
    bad_req = admin_client.post(
        f"/v1/admin/verifications/{vr.id}/request-info/",
        {"items": ["gst"], "message": "Invalid creator key should fail"},
        format="json",
    )
    assert bad_req.status_code == 400

    # Admin requests info with valid creator step keys
    msg = "Please provide a clearer photo of your Aadhaar card"
    req_resp = admin_client.post(
        f"/v1/admin/verifications/{vr.id}/request-info/",
        {"items": ["id", "bank"], "message": msg},
        format="json",
    )
    assert req_resp.status_code == 200, req_resp.json()
    assert req_resp.json()["data"]["verification"]["status"] == "info_requested"

    # KycProfile becomes rejected + rejectionReason so creator/brand UI shows rejected (not "Not started")
    assert req_resp.json()["data"]["verification"]["requestedItems"] == ["id", "bank"]
    list_item = admin_client.get("/v1/admin/verifications/?status=info_requested").json()["data"][0]
    assert list_item["requestedItems"] == ["id", "bank"]
    detail_item = admin_client.get(f"/v1/admin/verifications/{vr.id}/").json()["data"]
    assert detail_item["requestedItems"] == ["id", "bank"]
    vr.refresh_from_db()
    assert vr.status == VerificationStatus.INFO_REQUESTED
    assert vr.kyc_profile.status == KycStatus.REJECTED
    assert vr.kyc_profile.rejection_reason == msg
    assert vr.kyc_profile.requested_items == ["id", "bank"]

    # Emits kyc_rejected in-app notification
    notif = Notification.objects.filter(user=creator.user, type="kyc_rejected").first()
    assert notif is not None and notif.data["reason"] == msg

    # /v1/auth/me/ & /v1/kyc/ reflect rejected + rejectionReason + reopened steps
    assert creator.get("/v1/auth/me/").json()["data"]["kycStatus"] == "rejected"
    kyc_resp = creator.get("/v1/kyc/")
    assert kyc_resp.status_code == 200
    k_data = kyc_resp.json()["data"]
    assert k_data["status"] == "rejected"
    assert k_data["rejectionReason"] == msg
    assert k_data["reviewEtaAt"] is None
    assert k_data["steps"]["pan"]["done"] is True
    assert k_data["steps"]["id"]["done"] is False
    assert k_data["steps"]["bank"]["done"] is False
    assert k_data["review"] is not None
    assert k_data["review"]["requestedItems"] == ["id", "bank"]
    assert k_data["review"]["message"] == msg

    # Re-saving a reopened step restores its done flag
    creator.put(
        "/v1/kyc/bank/",
        {"accountHolderName": creator.user.full_name, "accountNumber": "123456784321", "ifsc": "HDFC0001234"},
        format="json",
    )
    assert creator.get("/v1/kyc/").json()["data"]["steps"]["bank"]["done"] is True

    # User can resubmit -> request goes back to pending with reviewEtaAt populated
    resubmit_resp = creator.post("/v1/kyc/submit/")
    assert resubmit_resp.status_code == 200
    assert resubmit_resp.json()["data"]["status"] == "pending"
    assert resubmit_resp.json()["data"]["reviewEtaAt"] is not None

    vr.refresh_from_db()
    assert vr.status == VerificationStatus.PENDING


def test_already_decided_verification_cannot_be_re_decided(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    # Reject first
    r1 = admin_client.post(f"/v1/admin/verifications/{vr.id}/reject/", {"reason": "First rejection"}, format="json")
    assert r1.status_code == 200

    # Try to approve already-rejected
    r_app = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert r_app.status_code == 409
    assert r_app.json()["error"]["code"] == "ALREADY_DECIDED"

    # Try to reject again
    r_rej = admin_client.post(f"/v1/admin/verifications/{vr.id}/reject/", {"reason": "Second rejection"}, format="json")
    assert r_rej.status_code == 409
    assert r_rej.json()["error"]["code"] == "ALREADY_DECIDED"

    # Try to request info
    r_inf = admin_client.post(
        f"/v1/admin/verifications/{vr.id}/request-info/",
        {"items": ["pan"], "message": "More info"},
        format="json",
    )
    assert r_inf.status_code == 409
    assert r_inf.json()["error"]["code"] == "ALREADY_DECIDED"


def test_admin_verifications_permissions_and_role_checks(creator: APIClient) -> None:
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    # 1. Anonymous -> 401
    anon = APIClient()
    assert anon.get("/v1/admin/verifications/").status_code == 401
    assert anon.post(f"/v1/admin/verifications/{vr.id}/approve/").status_code == 401

    # 2. Regular user (creator) -> 403
    assert creator.get("/v1/admin/verifications/").status_code == 403
    assert creator.post(f"/v1/admin/verifications/{vr.id}/approve/").status_code == 403

    # 3. Admin with finance role -> 403
    fin_client, _ = _make_admin_client(role=AdminRole.FINANCE)
    assert fin_client.get("/v1/admin/verifications/").status_code == 403
    assert fin_client.post(f"/v1/admin/verifications/{vr.id}/approve/").status_code == 403

    # 4. Admin with trust_safety role -> 200
    ts_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    assert ts_client.get("/v1/admin/verifications/").status_code == 200

    # 5. Super admin -> 200 (hierarchy allows super_admin)
    sa_client, _ = _make_admin_client(role=AdminRole.SUPER_ADMIN)
    assert sa_client.get("/v1/admin/verifications/").status_code == 200


def test_admin_verification_decisions_dispatch_outbound_email(creator: APIClient) -> None:
    from django.core import mail

    mail.outbox = []
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    creator.user.email = "creator_kyc_outbound@linkloom.test"
    creator.user.save()
    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    resp = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert resp.status_code == 200
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["creator_kyc_outbound@linkloom.test"]
    assert "KYC" in mail.outbox[0].subject


def test_admin_verification_detail_exposes_section4_fields(creator: APIClient) -> None:
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)

    cr = creator.user.creator
    cr.social_media_links = {"instagram": "testcreator", "youtube": "testchannel"}
    cr.platform_stats = {"instagram": {"followersCount": 25000, "engagementRate": 4.5, "avgViews": 12000}}
    cr.primary_platform = "instagram"
    cr.follower_count = 25000
    cr.save()

    _populate_kyc(creator.user)
    creator.post("/v1/kyc/submit/")
    vr = VerificationRequest.objects.get(user=creator.user)

    resp = admin_client.get(f"/v1/admin/verifications/{vr.id}/")
    assert resp.status_code == 200
    data = resp.json()["data"]

    # User & Account linking
    assert data["userId"] == str(creator.user.id)
    assert data["account"] == str(cr.id)

    # Legacy fields preserved
    assert "kyc" in data
    assert "profile" in data
    assert data["profile"]["id"] == str(cr.id)

    # id_doc / idDoc
    assert "id_doc" in data
    id_doc = data["id_doc"]
    assert id_doc["idType"] == "aadhaar"
    assert id_doc["type"] == "aadhaar"
    assert id_doc["uploadId"]
    assert id_doc["url"]
    assert id_doc["name"]
    assert id_doc["maskedNumber"]
    assert id_doc["matchStatus"]

    # pan
    assert "pan" in data
    pan = data["pan"]
    assert pan["name"]
    assert pan["last4"]
    assert pan["masked"]
    assert pan["matchStatus"]

    # bank
    assert "bank" in data
    bank = data["bank"]
    assert bank["holderName"]
    assert bank["accountHolder"]
    assert bank["last4"]
    assert bank["masked"]
    assert bank["ifsc"]
    assert bank["matchStatus"]

    # selfie
    assert data["selfie"] is None

    # documents
    assert "documents" in data
    assert isinstance(data["documents"], list)
    assert len(data["documents"]) >= 1
    doc = data["documents"][0]
    assert doc["uploadId"]
    assert doc["url"]
    assert doc["type"] == "aadhaar"
    assert doc["name"]

    # socials & social_accounts
    assert "socials" in data
    socials = data["socials"]
    assert socials["links"]["instagram"] == "testcreator"
    assert "accounts" in socials
    assert len(socials["accounts"]) >= 1
    assert any(acc["platform"] == "instagram" and acc["handle"] == "testcreator" for acc in socials["accounts"])

    assert "social_accounts" in data
    assert len(data["social_accounts"]) >= 1
    assert any(acc["platform"] == "instagram" and acc["handle"] == "testcreator" for acc in data["social_accounts"])


def test_kyc_submission_guarantees_creator_profile() -> None:
    import uuid

    from apps.creators.models import Creator
    from apps.identity.models import Role, User
    from apps.identity.services import issue_tokens

    # Create a user with role=creator but without creating a Creator row
    u = User.objects.create_user(
        email=f"orphan_creator_{uuid.uuid4().hex[:6]}@linkloom.test",
        password="Password123!",
        role=Role.CREATOR,
        full_name="Orphan Creator",
    )
    assert not Creator.objects.filter(user=u).exists()

    client = APIClient()
    tokens = issue_tokens(u)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.access}")
    client.user = u

    _populate_kyc(u)
    sub_resp = client.post("/v1/kyc/submit/")
    assert sub_resp.status_code == 200

    # Creator row is guaranteed to be created
    cr = Creator.objects.filter(user=u).first()
    assert cr is not None
    assert cr.display_name == "Orphan Creator"

    # Admin verification detail serializer returns populated profile and account
    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    vr = VerificationRequest.objects.get(user=u)
    resp = admin_client.get(f"/v1/admin/verifications/{vr.id}/")
    assert resp.status_code == 200
    res_data = resp.json()["data"]
    assert res_data["account"] == str(cr.id)
    assert res_data["profile"]["displayName"] == "Orphan Creator"


def test_creator_kyc_submit_and_approve_without_pan(make_creator: Any) -> None:
    import uuid

    from apps.kyc.services import _name_check

    # Calling _name_check without PAN name never emits a blocking failure
    missing_pan_check = _name_check("", "Test Creator")
    assert missing_pan_check["result"] == "warn"
    assert missing_pan_check["blocking"] is False

    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator = make_creator("Unverified Creator", approved=False, kyc=False)
    creator.user.creator.dob = date(1998, 1, 1)
    creator.user.creator.save()

    up = Upload.objects.create(
        owner=creator.user,
        kind=UploadKind.KYC_DOCUMENT,
        status=UploadStatus.READY,
        declared_content_type="application/pdf",
        declared_size=1024,
        staging_key=f"staging/kyc/{creator.user.id}/{uuid.uuid4()}.pdf",
        bucket="private",
        storage_key=f"kyc/{creator.user.id}/id.pdf",
        content_type="application/pdf",
        size_bytes=1024,
    )
    assert (
        creator.put("/v1/kyc/id/", {"idType": "aadhaar", "uploadId": str(up.id)}, format="json").status_code == 200
    )
    assert (
        creator.put(
            "/v1/kyc/bank/",
            {"accountHolderName": creator.user.full_name, "accountNumber": "123456784321", "ifsc": "HDFC0001234"},
            format="json",
        ).status_code
        == 200
    )

    sub_resp = creator.post("/v1/kyc/submit/")
    assert sub_resp.status_code == 200, sub_resp.json()

    vr = VerificationRequest.objects.get(user=creator.user)
    assert not any(c.get("key") == "name_match" for c in vr.checks)
    assert not any(c.get("blocking") is True for c in vr.checks)

    approve_resp = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert approve_resp.status_code == 200, approve_resp.json()

    vr.refresh_from_db()
    assert vr.status == VerificationStatus.APPROVED
    assert vr.kyc_profile.status == KycStatus.VERIFIED
    assert vr.kyc_profile.pan_verified is False
    assert vr.kyc_profile.bank_verified is True

    creator.user.creator.refresh_from_db()
    assert creator.user.creator.approval_status == "approved"


def test_creator_kyc_upi_detail_and_approval(make_creator: Any) -> None:
    import uuid

    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    creator = make_creator("UPI Creator", approved=False, kyc=False)
    creator.user.creator.dob = date(1998, 1, 1)
    creator.user.creator.save()

    up = Upload.objects.create(
        owner=creator.user,
        kind=UploadKind.KYC_DOCUMENT,
        status=UploadStatus.READY,
        declared_content_type="application/pdf",
        declared_size=1024,
        staging_key=f"staging/kyc/{creator.user.id}/{uuid.uuid4()}.pdf",
        bucket="private",
        storage_key=f"kyc/{creator.user.id}/id.pdf",
        content_type="application/pdf",
        size_bytes=1024,
    )
    assert (
        creator.put("/v1/kyc/id/", {"idType": "aadhaar", "uploadId": str(up.id)}, format="json").status_code == 200
    )
    assert (
        creator.put(
            "/v1/kyc/bank/",
            {"upiId": "creator.upi@okicici", "accountHolderName": "UPI Creator"},
            format="json",
        ).status_code
        == 200
    )
    assert creator.post("/v1/kyc/submit/").status_code == 200

    vr = VerificationRequest.objects.get(user=creator.user)
    assert not any(c.get("blocking") is True for c in vr.checks)

    detail_resp = admin_client.get(f"/v1/admin/verifications/{vr.id}/")
    assert detail_resp.status_code == 200, detail_resp.json()
    bank = detail_resp.json()["data"]["bank"]
    assert bank["kind"] == "UPI"
    assert bank["masked"] == "cr***@okicici"
    assert bank["upiId"] == "cr***@okicici"
    assert bank["holderName"] == "UPI Creator"
    assert bank["ifsc"] is None
    assert bank["payoutMethod"] == "upi"
    assert bank["matchStatus"] == "pending"

    approve_resp = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert approve_resp.status_code == 200, approve_resp.json()
    vr.refresh_from_db()
    assert vr.status == VerificationStatus.APPROVED
    assert vr.kyc_profile.status == KycStatus.VERIFIED
    assert vr.kyc_profile.bank_verified is True
    assert vr.kyc_profile.pan_verified is False
    creator.user.creator.refresh_from_db()
    assert creator.user.creator.approval_status == "approved"


def test_brand_kyc_minimal_submit_detail_upload_download_and_approval_without_gstin_or_cin(
    make_brand: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brand without gstin/cin/billing has no blockers, exposes full detail, and admin can download ID."""
    import uuid

    from apps.uploads import storage

    admin_client, admin_user = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    brand = make_brand("Minimal Brand Co", kyc=False)
    b = brand.user.brand
    b.gstin = ""
    b.cin = ""
    b.billing_address = {}
    b.save()

    up = Upload.objects.create(
        owner=brand.user,
        kind=UploadKind.KYC_DOCUMENT,
        status=UploadStatus.READY,
        declared_content_type="application/pdf",
        declared_size=2048,
        staging_key=f"staging/kyc/{brand.user.id}/{uuid.uuid4()}.pdf",
        bucket="private",
        storage_key=f"kyc/{brand.user.id}/brand_id.pdf",
        content_type="application/pdf",
        size_bytes=2048,
    )
    pan_resp = brand.put("/v1/kyc/pan/", {"pan": "AABCB1234F", "nameOnPan": "Minimal Brand Pvt Ltd"}, format="json")
    assert pan_resp.status_code == 200
    assert brand.put("/v1/kyc/id/", {"idType": "passport", "uploadId": str(up.id)}, format="json").status_code == 200
    assert (
        brand.put(
            "/v1/kyc/bank/",
            {"accountHolderName": "Minimal Brand Pvt Ltd", "accountNumber": "987654321012", "ifsc": "SBIN0001234"},
            format="json",
        ).status_code
        == 200
    )
    sub = brand.post("/v1/kyc/submit/")
    assert sub.status_code == 200, sub.json()
    assert sub.json()["data"]["reviewEtaAt"] is not None

    vr = VerificationRequest.objects.get(user=brand.user)
    assert not any(c.get("blocking") is True for c in vr.checks)

    detail = admin_client.get(f"/v1/admin/verifications/{vr.id}/")
    assert detail.status_code == 200
    d = detail.json()["data"]
    assert d["submittedAt"] is not None
    assert d["kyc"]["pan"]["nameOnPan"] == "Minimal Brand Pvt Ltd"
    assert d["kyc"]["pan"]["masked"] == "XXXXXX234F"
    assert d["kyc"]["idDocument"]["idType"] == "passport"
    assert d["kyc"]["idDocument"]["uploadId"] == str(up.id)
    assert d["kyc"]["bank"]["accountLast4"] == "1012"
    assert d["kyc"]["bank"]["accountHolderName"] == "Minimal Brand Pvt Ltd"
    assert d["kyc"]["bank"]["ifsc"] == "SBIN0001234"
    assert d["kyc"]["steps"]["pan"]["done"] is True
    assert d["kyc"]["steps"]["id"]["done"] is True
    assert d["kyc"]["steps"]["bank"]["done"] is True

    monkeypatch.setattr(storage, "signed_download_url", lambda bucket, key, ttl: f"https://cdn.test/{bucket}/{key}")
    dl = admin_client.get(f"/v1/uploads/{up.id}/download-url/")
    assert dl.status_code == 200, dl.json()
    assert dl.json()["data"]["url"].endswith(f"kyc/{brand.user.id}/brand_id.pdf")
    assert AuditLog.objects.filter(actor=admin_user, action="upload.view").exists()

    approve = admin_client.post(f"/v1/admin/verifications/{vr.id}/approve/")
    assert approve.status_code == 200, approve.json()
    assert brand.get("/v1/kyc/").json()["data"]["status"] == "verified"
    assert brand.get("/v1/auth/me/").json()["data"]["kycStatus"] == "verified"


def test_request_info_accepts_all_creator_and_brand_step_keys_and_dispatches_sms_and_email(
    creator: APIClient, brand: APIClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core import mail

    from apps.identity import providers

    admin_client, _ = _make_admin_client(role=AdminRole.TRUST_SAFETY)
    sms_sent: list[tuple[str, str]] = []
    monkeypatch.setattr(providers, "send_sms_message", lambda phone, msg: sms_sent.append((phone, msg)) or True)

    # Creator accepts all 5 keys: id, pan, bank, selfie, soc
    _populate_kyc(creator.user)
    creator.user.email = "creator_sms@linkloom.test"
    creator.user.phone = "+919988776655"
    creator.user.save()
    creator.post("/v1/kyc/submit/")
    c_vr = VerificationRequest.objects.get(user=creator.user)

    mail.outbox = []
    c_resp = admin_client.post(
        f"/v1/admin/verifications/{c_vr.id}/request-info/",
        {"items": ["id", "pan", "bank", "selfie", "soc"], "message": "Re-upload docs and socials"},
        format="json",
    )
    assert c_resp.status_code == 200, c_resp.json()
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["creator_sms@linkloom.test"]
    assert len(sms_sent) == 1 and sms_sent[0][0] == "+919988776655"
    assert Notification.objects.filter(user=creator.user, type="kyc_rejected").exists()

    # Brand accepts all 8 keys: pan, id, bank, gst, cin, per, mail, bill (rejects creator-only key 'selfie')
    _populate_kyc(brand.user)
    brand.user.phone = "+919988776644"
    brand.user.save()
    brand.post("/v1/kyc/submit/")
    b_vr = VerificationRequest.objects.get(user=brand.user)

    assert (
        admin_client.post(
            f"/v1/admin/verifications/{b_vr.id}/request-info/",
            {"items": ["selfie"], "message": "Selfie invalid for brand"},
            format="json",
        ).status_code
        == 400
    )

    b_resp = admin_client.post(
        f"/v1/admin/verifications/{b_vr.id}/request-info/",
        {"items": ["pan", "id", "bank", "gst", "cin", "per", "mail", "bill"], "message": "Need updated company docs"},
        format="json",
    )
    assert b_resp.status_code == 200, b_resp.json()
    assert len(sms_sent) == 2 and sms_sent[1][0] == "+919988776644"
    assert brand.get("/v1/kyc/").json()["data"]["status"] == "rejected"
    assert brand.get("/v1/kyc/").json()["data"]["rejectionReason"] == "Need updated company docs"
    assert brand.get("/v1/auth/me/").json()["data"]["kycStatus"] == "rejected"
    assert Notification.objects.filter(user=brand.user, type="kyc_rejected").exists()
