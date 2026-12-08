"""Admin console query budgets. Each query is a ~40 ms round trip in production, and a list must cost the same
whether it shows 3 rows or 300 (no per-row queries)."""

from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.identity.models import AdminRole, User, UserStatus
from apps.identity.tests.test_admin_slice4 import _make_admin_client

pytestmark = pytest.mark.django_db

BUDGETS = {
    "/v1/admin/system/dashboard/": 13,
    "/v1/admin/system/counts/": 2,
    "/v1/admin/verifications/": 4,
    "/v1/admin/campaigns/?filter=all": 4,
    "/v1/admin/moderation/abuse-reports/": 4,
    "/v1/admin/moderation/bid-alerts/": 4,
    "/v1/admin/support/tickets/": 5,
    "/v1/admin/finance/summary/": 4,
    "/v1/admin/finance/orders/pipeline/": 3,
    "/v1/admin/users/creators/": 6,
    "/v1/admin/users/featured-creators/": 4,
    "/v1/admin/users/brands/": 6,
}


def _queries(client: Any, url: str) -> int:
    client.get(url)  # warm caches
    with CaptureQueriesContext(connection) as q:
        assert client.get(url).status_code == 200
    return len(q.captured_queries)


def _grow(make_creator: Any, make_brand: Any, n: int) -> None:
    for _ in range(n):
        c = make_creator()
        User.objects.filter(pk=c.user.pk).update(status=UserStatus.SUSPENDED)  # suspension lookup per row too
        make_brand()


@pytest.mark.parametrize("url", list(BUDGETS))
def test_admin_query_budget_and_flat(url: str, make_creator: Any, make_brand: Any) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    _grow(make_creator, make_brand, 3)
    few = _queries(adm, url)
    _grow(make_creator, make_brand, 6)
    many = _queries(adm, url)
    assert many <= BUDGETS[url], f"{url}: {many} queries"
    assert many == few, f"{url} grows with rows: {few} -> {many} queries"


def test_finance_month_bounds_cross_year() -> None:
    from datetime import UTC, datetime

    from apps.money.admin_finance_views import _month_bounds

    bounds = _month_bounds(datetime(2026, 2, 17, 15, 30, tzinfo=UTC), 3)
    assert [(s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")) for s, e in bounds] == [
        ("2026-02-01", "2026-03-01"),
        ("2026-01-01", "2026-02-01"),
        ("2025-12-01", "2026-01-01"),
    ]


def test_count_many_one_round_trip_and_rejects_bad_names() -> None:
    from apps.core.query import count_many

    with CaptureQueriesContext(connection) as q:
        got = count_many(admins=User.objects.filter(role="admin"), everyone=User.objects.all())
    assert len(q.captured_queries) == 1
    assert got == {"admins": User.objects.filter(role="admin").count(), "everyone": User.objects.count()}
    with pytest.raises(ValueError):
        count_many(**{'x" FROM t; --': User.objects.all()})


@pytest.mark.parametrize(
    ("age_days", "recent", "old"),
    [(10, 4, 0), (10, 5, 0), (400, 5, 0), (400, 5, 60), (90, 6, 3), (90, 6, 0), (45, 8, 8), (0, 5, 0)],
)
def test_posting_spike_sql_matches_python(make_brand: Any, age_days: int, recent: int, old: int) -> None:
    """The brand list filters on posting spike in SQL; it must give the same answer as posting_spike()."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.brands.models import Brand
    from apps.campaigns.models import Campaign
    from apps.core.admin_lists import annotate_posting_spike, posting_spike

    now = timezone.now()
    make_brand()
    brand = Brand.objects.order_by("-created_at").first()
    Brand.objects.filter(pk=brand.pk).update(created_at=now - timedelta(days=age_days, hours=3))
    fields = {"title": "t", "brief": "b", "platform": "instagram", "deliverables": "1", "budget_min_paise": 1,
              "budget_max_paise": 2, "closes_at": now + timedelta(days=7)}  # fmt: skip
    made = [Campaign.objects.create(brand=brand, **fields) for _ in range(recent + old)]
    Campaign.objects.filter(pk__in=[c.pk for c in made[recent:]]).update(created_at=now - timedelta(days=40))
    brand.refresh_from_db()
    expected = posting_spike(recent=recent, total=recent + old, created_at=brand.created_at)
    with CaptureQueriesContext(connection) as q:
        got = annotate_posting_spike(Brand.objects.filter(pk=brand.pk)).values_list("posting_spike", flat=True).get()
    assert got == expected and len(q.captured_queries) == 1


def test_brand_list_spike_filter_is_flat(make_brand: Any) -> None:
    adm, _ = _make_admin_client(AdminRole.SUPER_ADMIN)
    for _ in range(2):
        make_brand()
    few = _queries(adm, "/v1/admin/users/brands/?postingSpike=false")
    for _ in range(6):
        make_brand()
    assert _queries(adm, "/v1/admin/users/brands/?postingSpike=false") == few
