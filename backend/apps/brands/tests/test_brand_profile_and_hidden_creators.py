from io import BytesIO
from typing import Any

import pytest
from django.conf import settings
from PIL import Image
from rest_framework.test import APIClient

from apps.uploads.models import Upload

pytestmark = pytest.mark.django_db


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (16, 16), color=(20, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def test_brand_profile_fields_privacy_logo_and_campaign_summary(
    brand: APIClient,
    creator: APIClient,
    anon: APIClient,
    campaign_payload: dict[str, Any],
    fake_storage: Any,
) -> None:
    # Patch brand profile with about, location, contactName, contactRole, billingEmail, website=null, logoUrl
    res = brand.patch(
        "/v1/brands/me/",
        {
            "about": "Clean skincare brand from Bengaluru.",
            "industry": "Skincare",
            "location": "Bengaluru, KA",
            "contactName": "Priya Nair",
            "contactRole": "Growth Lead",
            "billingEmail": "accounts@nimbubrand.in",
            "phone": "+919886512345",
            "website": None,
        },
        format="json",
    )
    assert res.status_code == 200, res.json()
    data = res.json()["data"]
    assert data["about"] == "Clean skincare brand from Bengaluru."
    assert data["location"] == "Bengaluru, KA"
    assert data["contactName"] == "Priya Nair"
    assert data["contactRole"] == "Growth Lead"
    assert data["billingEmail"] == "accounts@nimbubrand.in"
    assert data["phone"] == "+919886512345"
    assert data["website"] == ""

    # Upload a brand logo and verify upload completion sets signed logoUrl on brand + campaigns
    png = _png_bytes()
    init_res = brand.post(
        "/v1/uploads/",
        {"kind": "brand_logo", "contentType": "image/png", "sizeBytes": len(png), "filename": "logo.png"},
        format="json",
    )
    assert init_res.status_code == 201, init_res.json()
    up = init_res.json()["data"]
    upload_id = up["upload"]["id"]
    upload_obj = Upload.objects.get(pk=upload_id)
    fake_storage.put(settings.STORAGE_PRIVATE_BUCKET, upload_obj.staging_key, png, "image/png")

    comp_res = brand.post(f"/v1/uploads/{upload_id}/complete/", {}, format="json")
    assert comp_res.status_code == 200, comp_res.json()
    signed_logo = comp_res.json()["data"]["url"]
    assert signed_logo

    me_data = brand.get("/v1/brands/me/").json()["data"]
    assert me_data["logoUrl"]

    # Public brand profile (authenticated creator) sees about + location, NEVER contact/billing/phone
    brand_id = me_data["id"]
    pub_res = creator.get(f"/v1/brands/{brand_id}/")
    assert pub_res.status_code == 200, pub_res.json()
    pub = pub_res.json()["data"]
    assert pub["about"] == "Clean skincare brand from Bengaluru."
    assert pub["location"] == "Bengaluru, KA"
    assert pub["logoUrl"]
    for private_key in ("contactName", "contactRole", "billingEmail", "phone"):
        assert private_key not in pub

    # Campaign create + list/detail carry brand {id, name, logoUrl}
    camp_res = brand.post("/v1/campaigns/", campaign_payload, format="json")
    assert camp_res.status_code == 201, camp_res.json()
    camp = camp_res.json()["data"]
    assert camp["brand"]["id"] == brand_id
    assert camp["brand"]["name"] == "Nimbu Foods"
    assert camp["brand"]["logoUrl"]

    list_res = brand.get("/v1/campaigns/")
    assert list_res.status_code == 200
    assert list_res.json()["data"][0]["brand"]["logoUrl"]

    # Unauthenticated viewer cannot fetch private/brand profile
    assert anon.get(f"/v1/brands/{brand_id}/").status_code == 401


def test_brand_hidden_creators_crud(brand: APIClient, make_creator: Any, anon: APIClient) -> None:
    c1 = make_creator("Creator One")
    c2 = make_creator("Creator Two")
    c3 = make_creator("Creator Three")
    id1, id2, id3 = str(c1.user.creator.id), str(c2.user.creator.id), str(c3.user.creator.id)

    # Auth guards
    assert anon.get("/v1/brands/me/hidden-creators/").status_code == 401
    assert c1.get("/v1/brands/me/hidden-creators/").status_code == 403

    # Initially empty
    res = brand.get("/v1/brands/me/hidden-creators/")
    assert res.status_code == 200
    assert res.json()["data"] == []

    # PUT replaces list and deduplicates
    put_res = brand.put("/v1/brands/me/hidden-creators/", {"creatorIds": [id1, id2, id1]}, format="json")
    assert put_res.status_code == 200
    assert set(put_res.json()["data"]) == {id1, id2}
    assert len(put_res.json()["data"]) == 2

    # POST adds single creator (204)
    assert brand.post(f"/v1/brands/me/hidden-creators/{id3}/").status_code == 204
    assert set(brand.get("/v1/brands/me/hidden-creators/").json()["data"]) == {id1, id2, id3}

    # DELETE removes single creator (204, idempotent)
    assert brand.delete(f"/v1/brands/me/hidden-creators/{id2}/").status_code == 204
    assert brand.delete(f"/v1/brands/me/hidden-creators/{id2}/").status_code == 204
    assert set(brand.get("/v1/brands/me/hidden-creators/").json()["data"]) == {id1, id3}

    # PUT empty clears all
    assert brand.put("/v1/brands/me/hidden-creators/", {"creatorIds": []}, format="json").json()["data"] == []

    # Unknown creator returns 404
    unknown = "00000000-0000-0000-0000-000000000999"
    assert brand.post(f"/v1/brands/me/hidden-creators/{unknown}/").status_code == 404
    assert brand.put("/v1/brands/me/hidden-creators/", {"creatorIds": [unknown]}, format="json").status_code == 404
