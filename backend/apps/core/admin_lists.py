"""Batch helpers for admin account lists: per-row counts and suspension details in a fixed number of queries.

Each query is a round trip to the database (~40 ms in production), so a list must never query per row.
"""

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from django.db.models import (
    BooleanField,
    Case,
    Count,
    DurationField,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, ExtractDay, Greatest
from django.utils import timezone


def reports_count(target_type: str) -> Coalesce:
    """Abuse reports filed against the row's profile, as an annotation."""
    from apps.moderation.models import AbuseReport

    counted = (
        AbuseReport.objects.filter(target_type=target_type, target_id=OuterRef("id"))
        .order_by()
        .values("target_id")
        .annotate(n=Count("id"))
        .values("n")
    )
    return Coalesce(Subquery(counted, output_field=IntegerField()), 0)


def annotate_brand_stats(qs: QuerySet) -> QuerySet:
    since = timezone.now() - timedelta(days=30)
    return qs.annotate(
        campaign_count=Count("campaigns", distinct=True),
        recent_campaign_count=Count("campaigns", filter=Q(campaigns__created_at__gte=since), distinct=True),
        reports_count=reports_count("brand"),
    )


def posting_spike(*, recent: int, total: int, created_at: Any) -> bool:
    """More than 5 posts in 30 days and over twice the brand's monthly average."""
    if recent < 5:
        return False
    months_active = max(1.0, max(1, (timezone.now() - created_at).days) / 30.0)
    return recent > 2.0 * (total / months_active)


def annotate_posting_spike(qs: QuerySet) -> QuerySet:
    """posting_spike() as SQL, so the list can filter on it without loading every brand (it used to run two
    count queries per brand). Adds a boolean `posting_spike`; must agree with posting_spike() (tested)."""
    from apps.campaigns.models import Campaign

    now = timezone.now()

    def campaigns(*cond: Q) -> Coalesce:
        n = Campaign.objects.filter(*cond, brand=OuterRef("pk")).order_by().values("brand").annotate(n=Count("pk"))
        return Coalesce(Subquery(n.values("n"), output_field=IntegerField()), 0)

    days = Greatest(ExtractDay(ExpressionWrapper(Value(now) - F("created_at"), output_field=DurationField())), 1)
    months = Greatest(Cast(days, FloatField()) / 30.0, 1.0)
    return qs.annotate(
        _spike_recent=campaigns(Q(created_at__gte=now - timedelta(days=30))),
        _spike_limit=2.0 * Cast(campaigns(), FloatField()) / months,
    ).annotate(
        posting_spike=Case(
            When(Q(_spike_recent__gte=5) & Q(_spike_recent__gt=F("_spike_limit")), then=True),
            default=False,
            output_field=BooleanField(),
        )
    )


def load_suspensions(users: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Latest account.suspend audit entry per suspended user, in one query."""
    from apps.identity.models import AuditLog, UserStatus

    ids = [str(u.pk) for u in users if u is not None and u.status == UserStatus.SUSPENDED]
    found: dict[str, dict[str, Any]] = {}
    if not ids:
        return found
    entries = (
        AuditLog.objects.filter(entity_id__in=ids, action="account.suspend")
        .select_related("actor")
        .order_by("entity_id", "-created_at")
    )
    for audit in entries:
        if audit.entity_id in found:
            continue
        found[audit.entity_id] = _suspension_payload(audit)
    return found


def _suspension_payload(audit: Any) -> dict[str, Any]:
    actor = audit.actor
    return {
        "at": audit.created_at.isoformat() if audit.created_at else None,
        "by": (actor.email or actor.phone) if actor else "system",
        "reason": audit.metadata.get("reason", "") if isinstance(audit.metadata, dict) else "",
    }


def suspension_of(user: Any, context: dict[str, Any]) -> dict[str, Any] | None:
    """{at, by, reason} for a suspended user, else None. Uses the list's batch map when the view supplied one."""
    from apps.identity.models import AuditLog, UserStatus

    if user is None or user.status != UserStatus.SUSPENDED:
        return None
    batch = context.get("suspensions")
    if batch is not None:
        return batch.get(str(user.pk)) or {"at": None, "by": "system", "reason": "Account suspended"}
    audit = (
        AuditLog.objects.filter(entity_id=str(user.pk), action="account.suspend")
        .select_related("actor")
        .order_by("-created_at")
        .first()
    )
    return _suspension_payload(audit) if audit else {"at": None, "by": "system", "reason": "Account suspended"}
