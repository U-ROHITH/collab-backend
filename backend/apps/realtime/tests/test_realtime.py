from typing import Any

import pytest
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator

from apps.identity.models import User
from apps.identity.services import complete_signup
from apps.realtime.push import push_to_user
from apps.realtime.tickets import issue_ticket
from config.asgi import application

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]
ORIGIN = [(b"origin", b"http://localhost:5173")]


@database_sync_to_async
def make_user() -> User:
    user = User.objects.create_user(phone="+919999900001")
    complete_signup(user=user, role="creator", full_name="Live Tester")
    return User.objects.get(pk=user.pk)


async def connect(query: str) -> tuple[WebsocketCommunicator, bool, Any]:
    comm = WebsocketCommunicator(application, f"/ws/{query}", headers=ORIGIN)
    connected, code = await comm.connect()
    return comm, connected, code


async def test_rejects_missing_or_bad_ticket() -> None:
    for query in ("", "?ticket=nope"):
        comm, connected, code = await connect(query)
        assert not connected and code == 4401
        await comm.disconnect()


async def test_ticket_is_single_use_and_events_are_delivered() -> None:
    user = await make_user()
    ticket = await database_sync_to_async(issue_ticket)(user.pk)

    comm, connected, _ = await connect(f"?ticket={ticket}")
    assert connected
    assert (await comm.receive_json_from())["event"] == "connected"

    await database_sync_to_async(push_to_user)(user.pk, {"event": "new_message", "conversationId": "c1"})
    assert (await comm.receive_json_from(timeout=2)) == {"event": "new_message", "conversationId": "c1"}

    await comm.send_json_to({"type": "ping"})
    assert (await comm.receive_json_from()) == {"type": "pong"}

    reuse, ok, code = await connect(f"?ticket={ticket}")
    assert not ok and code == 4401
    await reuse.disconnect()
    await comm.disconnect()


async def test_ticket_endpoint_requires_auth(client: Any) -> None:
    resp = await database_sync_to_async(client.post)("/v1/realtime/ticket/")
    assert resp.status_code == 401


# --- Admin console stream and frontend origins ---------------------------------------------------------------


@database_sync_to_async
def make_admin() -> Any:
    from apps.identity.models import AdminRole
    from apps.identity.tests.test_admin_slice4 import _make_admin_client

    return _make_admin_client(AdminRole.TRUST_SAFETY)


async def test_admin_ticket_opens_admin_stream_and_gets_console_shaped_notifications() -> None:
    from apps.notifications.services import notify_admins

    client, admin = await make_admin()
    resp = await database_sync_to_async(client.post)("/v1/admin/realtime/ticket/")
    assert resp.status_code == 200
    comm, connected, _ = await connect(f"?ticket={resp.json()['data']['ticket']}")
    assert connected and (await comm.receive_json_from())["event"] == "connected"

    await database_sync_to_async(notify_admins)(
        type="support_new", title="New ticket", body="hi", data={"ticketId": "t-1"}
    )
    event = await comm.receive_json_from(timeout=2)
    n = event["notification"]
    assert event["event"] == "notification"
    assert (n["kind"], n["type"], n["targetType"], n["targetId"], n["read"]) == (
        "support", "support_new", "ticket", "t-1", False
    )  # fmt: skip
    assert n["body"] == "hi" and n["createdAt"]
    await comm.disconnect()


async def test_tickets_only_open_the_stream_they_were_issued_for() -> None:
    from apps.realtime.tickets import ADMIN

    _, admin = await make_admin()
    creator = await make_user()
    for user, audience in ((admin, "app"), (creator, ADMIN)):  # app ticket for an admin, console ticket for a creator
        ticket = await database_sync_to_async(issue_ticket)(user.pk, audience)
        comm, ok, code = await connect(f"?ticket={ticket}")
        assert not ok and code == 4401
        await comm.disconnect()


async def test_admin_ticket_needs_full_admin_sign_in(client: Any) -> None:
    resp = await database_sync_to_async(client.post)("/v1/admin/realtime/ticket/")
    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        ("https://linkloom.burntstack.in", True),  # CORS list
        ("https://linkloom-orcin.vercel.app", True),  # CORS list, not an API host: was refused before
        ("https://linkloom-frontend-git-x-1.vercel.app", True),  # CORS regex (preview builds)
        ("https://api.linkloom.burntstack.in", True),  # ALLOWED_HOSTS
        ("https://evil.example.com", False),
        ("http://linkloom.burntstack.in", False),  # wrong scheme
    ],
)
async def test_websocket_origins_follow_the_rest_api(settings: Any, origin: str, allowed: bool) -> None:
    settings.ALLOWED_HOSTS = ["api.linkloom.burntstack.in"]
    settings.CORS_ALLOWED_ORIGINS = ["https://linkloom.burntstack.in", "https://linkloom-orcin.vercel.app"]
    settings.CORS_ALLOWED_ORIGIN_REGEXES = [r"^https://linkloom-frontend-[a-z0-9-]+\.vercel\.app$"]
    settings.CORS_ALLOW_ALL_ORIGINS = False
    user = await make_user()
    ticket = await database_sync_to_async(issue_ticket)(user.pk)
    comm = WebsocketCommunicator(application, f"/ws/?ticket={ticket}", headers=[(b"origin", origin.encode())])
    connected, _ = await comm.connect()
    assert connected is allowed
    await comm.disconnect()
