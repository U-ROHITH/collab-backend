"""Brand Instagram handle: saved as a bare username on /v1/brands/me/ and shown to creators."""

from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.brands.models import Brand
from apps.brands.serializers import BrandBriefSerializer
from apps.core.parties import brand_public

pytestmark = pytest.mark.django_db

ME = "/v1/brands/me/"


def test_instagram_empty_string_when_not_set(brand: APIClient) -> None:
    r = brand.get(ME)
    assert r.status_code == 200
    assert r.json()["data"]["instagram"] == ""


def test_patch_saves_and_get_returns_username(brand: APIClient) -> None:
    r = brand.patch(ME, {"instagram": "mirevo.skin"}, format="json")
    assert r.status_code == 200, r.json()
    assert r.json()["data"]["instagram"] == "mirevo.skin"
    assert brand.get(ME).json()["data"]["instagram"] == "mirevo.skin"


@pytest.mark.parametrize(
    ("sent", "saved"),
    [
        ("@mirevo.skin", "mirevo.skin"),
        ("https://www.instagram.com/mirevo.skin/?hl=en", "mirevo.skin"),
        ("  mirevo_skin  ", "mirevo_skin"),
        ("", ""),
        (None, ""),
    ],
)
def test_patch_normalizes(brand: APIClient, sent: Any, saved: str) -> None:
    Brand.objects.filter(owner=brand.user).update(instagram="old.handle")
    r = brand.patch(ME, {"instagram": sent}, format="json")
    assert r.status_code == 200, r.json()
    assert Brand.objects.get(owner=brand.user).instagram == saved


@pytest.mark.parametrize("bad", ["a" * 31, "mirevo skin", "mirevo-skin", "mirévo", "@", "mirevo/skin"])
def test_patch_refuses_invalid_username(brand: APIClient, bad: str) -> None:
    r = brand.patch(ME, {"instagram": bad}, format="json")
    assert r.status_code == 400, r.json()
    assert "instagram" in r.json()["error"]["details"]


def test_socials_map_instagram_is_checked_too(brand: APIClient) -> None:
    r = brand.patch(ME, {"socials": {"instagram": "@mirevo.skin"}}, format="json")
    assert r.status_code == 200, r.json()
    assert Brand.objects.get(owner=brand.user).instagram == "mirevo.skin"
    r = brand.patch(ME, {"socials": {"instagram": "not valid!"}}, format="json")
    assert r.status_code == 400 and "socials" in r.json()["error"]["details"]


def test_get_returns_bare_username_for_old_saved_links(brand: APIClient) -> None:
    Brand.objects.filter(owner=brand.user).update(instagram="https://instagram.com/mirevo.skin/")
    assert brand.get(ME).json()["data"]["instagram"] == "mirevo.skin"


def test_creators_see_brand_instagram(brand: APIClient) -> None:
    b = Brand.objects.get(owner=brand.user)
    assert brand_public(b)["instagram"] == ""
    Brand.objects.filter(pk=b.pk).update(instagram="mirevo.skin")
    b.refresh_from_db()
    assert brand_public(b)["instagram"] == "mirevo.skin"
    assert BrandBriefSerializer(b).data["instagram"] == "mirevo.skin"
