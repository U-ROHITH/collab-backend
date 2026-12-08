"""Boundary and validation tests for Requirement #13 rupee amount limits across packages, collabs, offers, and bids."""

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from tests.fixtures import USAGE_RIGHTS

pytestmark = pytest.mark.django_db

ONE_THOUSAND_PAISE = 100_000  # ₹1,000
ONE_LAKH_PAISE = 10_000_000  # ₹1,00,000
TEN_LAKH_PAISE = 100_000_000  # ₹10,00,000


def test_package_price_bounds(creator: APIClient) -> None:
    base = {
        "title": "Sponsored Reel",
        "platform": "instagram",
        "deliverables": "1 Reel",
        "deliveryDays": 3,
    }

    low = creator.post("/v1/creators/me/packages/", {**base, "price": ONE_THOUSAND_PAISE - 1}, format="json")
    assert low.status_code == 400 and "price" in low.json()["error"]["details"]

    high = creator.post("/v1/creators/me/packages/", {**base, "price": ONE_LAKH_PAISE + 1}, format="json")
    assert high.status_code == 400 and "price" in high.json()["error"]["details"]

    ok_min = creator.post("/v1/creators/me/packages/", {**base, "price": ONE_THOUSAND_PAISE}, format="json")
    assert ok_min.status_code == 201, ok_min.json()
    pkg_id = ok_min.json()["data"]["id"]

    ok_max = creator.post("/v1/creators/me/packages/", {**base, "price": ONE_LAKH_PAISE}, format="json")
    assert ok_max.status_code == 201, ok_max.json()

    # PATCH bounds also enforced
    patch_low = creator.patch(f"/v1/creators/me/packages/{pkg_id}/", {"price": ONE_THOUSAND_PAISE - 1}, format="json")
    assert patch_low.status_code == 400 and "price" in patch_low.json()["error"]["details"]
    patch_high = creator.patch(f"/v1/creators/me/packages/{pkg_id}/", {"price": ONE_LAKH_PAISE + 1}, format="json")
    assert patch_high.status_code == 400 and "price" in patch_high.json()["error"]["details"]
    assert (
        creator.patch(f"/v1/creators/me/packages/{pkg_id}/", {"price": ONE_LAKH_PAISE}, format="json").status_code
        == 200
    )


def test_campaign_budget_bounds(brand: APIClient, campaign_payload: dict[str, Any]) -> None:
    low_min = brand.post("/v1/campaigns/", {**campaign_payload, "budgetMin": ONE_THOUSAND_PAISE - 1}, format="json")
    assert low_min.status_code == 400 and "budgetMin" in low_min.json()["error"]["details"]

    low_max = brand.post("/v1/campaigns/", {**campaign_payload, "budgetMax": ONE_THOUSAND_PAISE - 1}, format="json")
    assert low_max.status_code == 400 and "budgetMax" in low_max.json()["error"]["details"]

    high_max = brand.post("/v1/campaigns/", {**campaign_payload, "budgetMax": TEN_LAKH_PAISE + 1}, format="json")
    assert high_max.status_code == 400 and "budgetMax" in high_max.json()["error"]["details"]

    inverted = brand.post(
        "/v1/campaigns/",
        {**campaign_payload, "budgetMin": 500_000, "budgetMax": 400_000},
        format="json",
    )
    assert inverted.status_code == 400 and "budgetMin" in inverted.json()["error"]["details"]

    ok = brand.post(
        "/v1/campaigns/",
        {**campaign_payload, "budgetMin": ONE_THOUSAND_PAISE, "budgetMax": TEN_LAKH_PAISE},
        format="json",
    )
    assert ok.status_code == 201, ok.json()
    cid = ok.json()["data"]["id"]

    # Partial PATCH bounds & range checks
    assert brand.patch(f"/v1/campaigns/{cid}/", {"budgetMax": TEN_LAKH_PAISE + 1}, format="json").status_code == 400
    assert brand.patch(f"/v1/campaigns/{cid}/", {"budgetMin": ONE_THOUSAND_PAISE - 1}, format="json").status_code == 400
    assert (
        brand.patch(f"/v1/campaigns/{cid}/", {"budgetMax": 400_000, "budgetMin": 500_000}, format="json").status_code
        == 400
    )
    assert (
        brand.patch(
            f"/v1/campaigns/{cid}/",
            {"budgetMin": ONE_THOUSAND_PAISE, "budgetMax": TEN_LAKH_PAISE},
            format="json",
        ).status_code
        == 200
    )


def test_direct_offer_budget_bounds(brand: APIClient, creator: APIClient) -> None:
    offer_base = {
        "creatorId": str(creator.user.creator.id),
        "deliverable": "1 Reel + Story",
        "deadline": (timezone.now() + timedelta(days=7)).date().isoformat(),
        "message": "Direct collaboration offer",
        "usageRights": USAGE_RIGHTS,
    }

    low = brand.post("/v1/offers/", {**offer_base, "budget": ONE_THOUSAND_PAISE - 1}, format="json")
    assert low.status_code == 400 and "budget" in low.json()["error"]["details"]

    high = brand.post("/v1/offers/", {**offer_base, "budget": TEN_LAKH_PAISE + 1}, format="json")
    assert high.status_code == 400 and "budget" in high.json()["error"]["details"]

    assert brand.post("/v1/offers/", {**offer_base, "budget": ONE_THOUSAND_PAISE}, format="json").status_code == 201
    assert brand.post("/v1/offers/", {**offer_base, "budget": TEN_LAKH_PAISE}, format="json").status_code == 201


def test_bid_price_min_and_campaign_cap_bounds(
    brand: APIClient, make_creator: Any, campaign_payload: dict[str, Any]
) -> None:
    cap = 5_000_000  # ₹50,000
    camp = brand.post(
        "/v1/campaigns/",
        {**campaign_payload, "budgetMin": ONE_THOUSAND_PAISE, "budgetMax": cap},
        format="json",
    ).json()["data"]
    max_camp = brand.post(
        "/v1/campaigns/",
        {**campaign_payload, "budgetMin": ONE_THOUSAND_PAISE, "budgetMax": TEN_LAKH_PAISE},
        format="json",
    ).json()["data"]

    c1 = make_creator("Min Bid Creator")
    c2 = make_creator("Max Bid Creator")

    low = c1.post(
        f"/v1/campaigns/{camp['id']}/bids/",
        {"price": ONE_THOUSAND_PAISE - 1, "message": "Below min", "deliveryDays": 3},
        format="json",
    )
    assert low.status_code == 400 and "price" in low.json()["error"]["details"]

    over = c1.post(
        f"/v1/campaigns/{camp['id']}/bids/",
        {"price": cap + 1, "message": "Above budgetMax", "deliveryDays": 3},
        format="json",
    )
    assert over.status_code == 400 and "price" in over.json()["error"]["details"]

    # Exact ₹1,000 minimum succeeds
    ok_min = c1.post(
        f"/v1/campaigns/{camp['id']}/bids/",
        {"price": ONE_THOUSAND_PAISE, "message": "At min", "deliveryDays": 3},
        format="json",
    )
    assert ok_min.status_code == 201, ok_min.json()
    bid_id = ok_min.json()["data"]["id"]

    # PATCH below ₹1,000 or above budgetMax returns 400 on price
    patch_low = c1.patch(f"/v1/campaigns/{camp['id']}/bids/{bid_id}/", {"price": ONE_THOUSAND_PAISE - 1}, format="json")
    assert patch_low.status_code == 400 and "price" in patch_low.json()["error"]["details"]
    patch_high = c1.patch(f"/v1/campaigns/{camp['id']}/bids/{bid_id}/", {"price": cap + 1}, format="json")
    assert patch_high.status_code == 400 and "price" in patch_high.json()["error"]["details"]

    # Exact budgetMax (both ₹50,000 and ₹10,00,000) succeeds
    assert (
        c2.post(
            f"/v1/campaigns/{camp['id']}/bids/",
            {"price": cap, "message": "At budgetMax", "deliveryDays": 3},
            format="json",
        ).status_code
        == 201
    )
    assert (
        c2.post(
            f"/v1/campaigns/{max_camp['id']}/bids/",
            {"price": TEN_LAKH_PAISE, "message": "At 10L cap", "deliveryDays": 3},
            format="json",
        ).status_code
        == 201
    )
