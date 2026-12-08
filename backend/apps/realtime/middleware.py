from typing import Any
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware

from apps.realtime.tickets import ADMIN, consume_ticket


@database_sync_to_async
def _load_active_user(audience: str, user_id: str) -> Any:
    """A console ticket only opens an admin's stream, an app ticket only a creator's or brand's."""
    from apps.identity.models import Role, User

    user = User.objects.filter(pk=user_id).first()
    if user is None or not user.is_active:
        return None
    if audience == ADMIN:
        return user if user.role == Role.ADMIN and user.is_staff else None
    return user if user.role in (Role.BRAND, Role.CREATOR) else None


class TicketAuthMiddleware(BaseMiddleware):
    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> Any:
        query = parse_qs(scope.get("query_string", b"").decode())
        ticket = (query.get("ticket") or [""])[0]
        found = await database_sync_to_async(consume_ticket)(ticket)
        scope["user"] = await _load_active_user(*found) if found else None
        return await super().__call__(scope, receive, send)
