"""CORS: only the configured frontend origin is allowed; other sites and legacy origins aren't."""

import pytest
from django.test import Client

ORCIN = "https://linkloom-orcin.vercel.app"
OLD_FRONTEND = "https://linkloom-frontend.vercel.app"


@pytest.fixture
def cors(settings):  # type: ignore[no-untyped-def]
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = [ORCIN]
    settings.CORS_ALLOWED_ORIGIN_REGEXES = []


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        (ORCIN, True),
        (OLD_FRONTEND, False),
        ("https://linkloom-frontend-git-main-team.vercel.app", False),
        ("https://linkloom-orcin-git-main-team.vercel.app", False),
        ("https://evil.example.com", False),
        ("https://linkloom-orcin.vercel.app.evil.com", False),
        ("http://linkloom-orcin.vercel.app", False),
    ],
)
@pytest.mark.django_db
def test_cors_origins(cors: None, origin: str, allowed: bool) -> None:
    resp = Client().options("/v1/campaigns/", HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET")
    assert (resp.headers.get("Access-Control-Allow-Origin") == origin) is allowed


def test_default_csrf_trusted_origins_excludes_legacy_frontend(settings) -> None:  # type: ignore[no-untyped-def]
    assert ORCIN in settings.CSRF_TRUSTED_ORIGINS
    assert OLD_FRONTEND not in settings.CSRF_TRUSTED_ORIGINS
