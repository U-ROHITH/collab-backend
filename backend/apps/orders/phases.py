"""The admin console's order phases, derived from the order state machine."""

from django.db.models import Q
from django.utils import timezone

from apps.orders.models import Order, OrderStatus

# funded: paid, the creator hasn't opened it yet; in_progress: paid and opened by the creator.
PHASE_FILTERS: dict[str, Q] = {
    "funded": Q(status=OrderStatus.FUNDED, started_at__isnull=True),
    "in_progress": Q(status=OrderStatus.FUNDED, started_at__isnull=False),
    "submitted": Q(status=OrderStatus.DRAFT_SUBMITTED),
    "revision": Q(status=OrderStatus.REVISION_REQUESTED),
    "approved": Q(status=OrderStatus.APPROVED),
    "disputed": Q(status=OrderStatus.DISPUTED),
}


def mark_started(order: Order) -> None:
    """The creator opened a funded order: it's now in progress."""
    if order.status == OrderStatus.FUNDED and order.started_at is None:
        now = timezone.now()
        Order.objects.filter(pk=order.pk, started_at__isnull=True).update(started_at=now)
        order.started_at = now
