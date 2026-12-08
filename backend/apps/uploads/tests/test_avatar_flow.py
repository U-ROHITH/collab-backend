from typing import Any

import pytest

from apps.uploads.tests.test_uploads import png_with_gps_exif, staging_key

pytestmark = pytest.mark.django_db


def test_uploads_flexible_payload_names(creator: Any, fake_storage: Any) -> None:
    # Test mimeType instead of contentType, sizeBytes instead of size, and extra filename
    r = creator.post(
        "/v1/uploads/",
        {
            "kind": "avatar",
            "mimeType": "image/jpeg",
            "sizeBytes": 2048,
            "filename": "my-photo.jpg",
        },
        format="json",
    )
    assert r.status_code == 201, r.json()
    data = r.json()["data"]
    assert data["upload"]["kind"] == "avatar"
    assert data["upload"]["status"] == "pending"

    # Test fileSize
    r2 = creator.post(
        "/v1/uploads/",
        {
            "kind": "avatar",
            "contentType": "image/png",
            "fileSize": 1024,
            "name": "profile.png",
        },
        format="json",
    )
    assert r2.status_code == 201, r2.json()


def test_creator_avatar_upload_and_auth_me(creator: Any, fake_storage: Any) -> None:
    # Initially avatarUrl is None
    me = creator.get("/v1/auth/me/").json()["data"]
    assert me["avatarUrl"] is None

    creator_me = creator.get("/v1/creators/me/").json()["data"]
    assert creator_me["avatarUrl"] is None

    # Upload avatar
    data = png_with_gps_exif()
    up_res = creator.post(
        "/v1/uploads/",
        {"kind": "avatar", "mimeType": "image/png", "size": len(data), "filename": "avatar.png"},
        format="json",
    ).json()["data"]

    fake_storage.put("private", staging_key(up_res["upload"]["id"]), data, "image/png")
    done = creator.post(f"/v1/uploads/{up_res['upload']['id']}/complete/")
    assert done.status_code == 200
    public_url = done.json()["data"]["url"]
    assert public_url

    # Check /v1/auth/me/ has avatarUrl
    from apps.creators.tests.test_avatar_visibility import _assert_signed_match

    me_after = creator.get("/v1/auth/me/").json()["data"]
    _assert_signed_match(me_after["avatarUrl"], public_url)

    # Check /v1/creators/me/ has avatarUrl
    cr_after = creator.get("/v1/creators/me/").json()["data"]
    _assert_signed_match(cr_after["avatarUrl"], public_url)


def test_brand_avatar_upload_and_auth_me(brand: Any, fake_storage: Any) -> None:
    # Brand can upload avatar kind or brand_logo kind
    data = png_with_gps_exif()
    up_res = brand.post(
        "/v1/uploads/",
        {"kind": "avatar", "contentType": "image/png", "size": len(data)},
        format="json",
    ).json()["data"]

    fake_storage.put("private", staging_key(up_res["upload"]["id"]), data, "image/png")
    done = brand.post(f"/v1/uploads/{up_res['upload']['id']}/complete/")
    assert done.status_code == 200
    public_url = done.json()["data"]["url"]

    # Check /v1/auth/me/ has avatarUrl
    from apps.creators.tests.test_avatar_visibility import _assert_signed_match

    me = brand.get("/v1/auth/me/").json()["data"]
    _assert_signed_match(me["avatarUrl"], public_url)

    # Check /v1/brands/me/ has logoUrl and avatarUrl
    b_me = brand.get("/v1/brands/me/").json()["data"]
    _assert_signed_match(b_me["logoUrl"], public_url)
    assert b_me["avatarUrl"] == b_me["logoUrl"]


def test_patch_creator_avatar_url_and_upload_id(creator: Any, anon: Any, fake_storage: Any) -> None:
    # Direct patch of avatarUrl returns a 1-hour signed URL resolving to the patched image
    r = creator.patch("/v1/creators/me/", {"avatarUrl": "https://cdn.example.com/pic.jpg"}, format="json")
    assert r.status_code == 200, r.json()
    signed = r.json()["data"]["avatarUrl"]
    assert signed and "/v1/media/signed/?" in signed and "exp=" in signed and "sig=" in signed
    redir = anon.get(signed)
    assert redir.status_code == 302 and redir["Location"] == "https://cdn.example.com/pic.jpg"

    # Patch with avatarUploadId
    data = png_with_gps_exif()
    up = creator.post(
        "/v1/uploads/",
        {"kind": "avatar", "size": len(data), "contentType": "image/png"},
        format="json",
    ).json()["data"]["upload"]
    fake_storage.put("private", staging_key(up["id"]), data, "image/png")
    done = creator.post(f"/v1/uploads/{up['id']}/complete/").json()["data"]

    r2 = creator.patch("/v1/creators/me/", {"avatarUploadId": up["id"]}, format="json")
    assert r2.status_code == 200
    r2_url = r2.json()["data"]["avatarUrl"]
    assert r2_url and "/v1/media/signed/?" in r2_url
    up_redir = anon.get(r2_url)
    assert up_redir.status_code == 302 and up_redir["Location"].startswith("https://storage.test/signed/public-media/")
    assert anon.get(done["url"]).status_code == 302


def test_patch_brand_logo_and_avatar(brand: Any, anon: Any, fake_storage: Any) -> None:
    # Direct patch of logoUrl / avatarUrl emits signed URLs
    r = brand.patch("/v1/brands/me/", {"logoUrl": "https://cdn.example.com/logo.jpg"}, format="json")
    assert r.status_code == 200, r.json()
    signed_logo = r.json()["data"]["logoUrl"]
    assert signed_logo and "/v1/media/signed/?" in signed_logo and "exp=" in signed_logo and "sig=" in signed_logo
    assert r.json()["data"]["avatarUrl"] == signed_logo
    redir = anon.get(signed_logo)
    assert redir.status_code == 302 and redir["Location"] == "https://cdn.example.com/logo.jpg"

    # Patch with avatarUrl alias
    r2 = brand.patch("/v1/brands/me/", {"avatarUrl": "https://cdn.example.com/brand-avatar.jpg"}, format="json")
    assert r2.status_code == 200
    signed_alias = r2.json()["data"]["logoUrl"]
    assert signed_alias and "/v1/media/signed/?" in signed_alias
    redir2 = anon.get(signed_alias)
    assert redir2.status_code == 302 and redir2["Location"] == "https://cdn.example.com/brand-avatar.jpg"


def test_signed_avatar_and_logo_urls_ttl_expiry_and_tamper_rejection(
    creator: Any, brand: Any, anon: Any, fake_storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from urllib.parse import parse_qs, urlencode, urlparse

    from django.conf import settings

    from apps.core.media import sign_media_url
    from apps.identity.models import AdminRole, Role, User
    from apps.identity.services import issue_admin_tokens

    assert settings.MEDIA_SIGNED_URL_TTL_SECONDS == 3600

    # Upload creator avatar and brand logo
    data = png_with_gps_exif()
    c_up = creator.post(
        "/v1/uploads/",
        {"kind": "avatar", "contentType": "image/png", "size": len(data)},
        format="json",
    ).json()["data"]["upload"]
    fake_storage.put("private", staging_key(c_up["id"]), data, "image/png")
    creator.post(f"/v1/uploads/{c_up['id']}/complete/")

    b_up = brand.post(
        "/v1/uploads/",
        {"kind": "brand_logo", "contentType": "image/png", "size": len(data)},
        format="json",
    ).json()["data"]["upload"]
    fake_storage.put("private", staging_key(b_up["id"]), data, "image/png")
    brand.post(f"/v1/uploads/{b_up['id']}/complete/")

    # Self, public, and admin endpoints all return signed URLs with ~1 hour TTL (never raw public URLs)
    admin = User.objects.create_user(
        email="media_admin@example.com", role=Role.ADMIN, admin_role=AdminRole.SUPER_ADMIN, is_staff=True
    )
    adm = creator.__class__()
    adm.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_admin_tokens(admin).access}")

    now_ts = int(time.time())
    urls_to_check = [
        creator.get("/v1/creators/me/").json()["data"]["avatarUrl"],
        anon.get(f"/v1/creators/{creator.user.creator.id}/").json()["data"]["avatarUrl"],
        adm.get(f"/v1/admin/users/creators/{creator.user.creator.id}/").json()["data"]["avatarUrl"],
        brand.get("/v1/brands/me/").json()["data"]["logoUrl"],
        adm.get(f"/v1/admin/users/brands/{brand.user.brand.id}/").json()["data"]["logoUrl"],
    ]
    for signed_url in urls_to_check:
        assert signed_url and "/v1/media/signed/?" in signed_url
        assert "object/public" not in signed_url
        qs = parse_qs(urlparse(signed_url).query)
        exp = int(qs["exp"][0])
        assert 3590 <= exp - now_ts <= 3605
        assert qs["sig"][0]
        res = anon.get(signed_url)
        assert res.status_code == 302
        assert res["Location"].startswith("https://storage.test/signed/public-media/")
        assert "no-store" in res["Cache-Control"]

    # Tampering with signature, expiry, target, or omitting signature is rejected
    parsed = urlparse(urls_to_check[0])
    qs = parse_qs(parsed.query)
    u_val, exp_val, sig_val = qs["u"][0], qs["exp"][0], qs["sig"][0]

    bad_sig = f"/v1/media/signed/?{urlencode({'u': u_val, 'exp': exp_val, 'sig': '0' * 64})}"
    assert anon.get(bad_sig).status_code == 403
    bad_exp = f"/v1/media/signed/?{urlencode({'u': u_val, 'exp': str(int(exp_val) + 10), 'sig': sig_val})}"
    assert anon.get(bad_exp).status_code == 403
    bad_u = f"/v1/media/signed/?{urlencode({'u': u_val + 'x', 'exp': exp_val, 'sig': sig_val})}"
    assert anon.get(bad_u).status_code == 403
    assert anon.get("/v1/media/signed/").status_code == 403

    # Expired after 1-hour TTL is rejected with 403 MEDIA_URL_EXPIRED
    issued_at = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: issued_at)
    expiring_url = sign_media_url("https://cdn.example.com/timed.webp", now=issued_at)
    assert expiring_url and anon.get(expiring_url).status_code == 302

    monkeypatch.setattr(time, "time", lambda: issued_at + 3600)
    expired_resp = anon.get(expiring_url)
    assert expired_resp.status_code == 403
    assert expired_resp.json()["error"]["code"] == "MEDIA_URL_EXPIRED"
