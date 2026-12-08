from typing import Any
from uuid import UUID

from django.utils import timezone

from apps.core.exceptions import NotFound
from apps.notifications.models import Notification


def notify(  # noqa: PLR0913
    *,
    user_id: Any,
    type: str,  # noqa: A002
    title: str,
    body: str = "",
    data: dict[str, Any] | None = None,
    push: bool = True,
) -> Notification:
    """In-app notification, written in the caller's transaction (rolls back with it).

    Also pushed live over WebSocket after commit. Web push and email come later (outbox).
    """
    from apps.realtime.push import push_to_user

    n = Notification.objects.create(user_id=user_id, type=type, title=title, body=body, data=data or {})
    if not push:
        return n
    push_to_user(
        user_id,
        {
            "event": "notification",
            "notification": {"id": str(n.id), "type": n.type, "title": n.title, "data": n.data, "read": False},
        },
    )
    return n


def notify_admins(
    *,
    type: str,
    title: str,
    body: str = "",
    data: dict[str, Any] | None = None,
) -> list[Notification]:
    from apps.identity.models import Role, User, UserStatus
    from apps.notifications.admin_views import AdminNotificationOutput
    from apps.realtime.push import push_to_user

    admins = User.objects.filter(role=Role.ADMIN, is_staff=True, status=UserStatus.ACTIVE).values_list("id", flat=True)
    created = []
    for admin_id in admins:
        n = notify(user_id=admin_id, type=type, title=title, body=body, data=data, push=False)
        # The console gets the same shape as GET /v1/admin/system/notifications/, so it can prepend it as-is and
        # refresh its badge counts.
        push_to_user(admin_id, {"event": "notification", "notification": dict(AdminNotificationOutput(n).data)})
        created.append(n)
    return created


def mark_read(*, user: Any, notification_id: UUID) -> Notification:
    n = Notification.objects.filter(pk=notification_id, user=user).first()
    if n is None:
        raise NotFound()
    if n.read_at is None:
        n.read_at = timezone.now()
        n.save(update_fields=["read_at", "updated_at"])
    return n


def mark_all_read(*, user: Any) -> int:
    return Notification.objects.filter(user=user, read_at__isnull=True).update(read_at=timezone.now())
