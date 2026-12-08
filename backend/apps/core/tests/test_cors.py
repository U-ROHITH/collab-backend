"""CORS & CSRF: only configured production frontend/API origins are allowed; legacy origins aren't."""

import pytest
from django.test import Client

PROD_WEB = "https://linkloom.burntstack.in"
PROD_API = "https://api.linkloom.burntstack.in"
ORCIN = "https://linkloom-orcin.vercel.app"
OLD_FRONTEND = "https://linkloom-frontend.vercel.app"


@pytest.fixture
def cors(settings):  # type: ignore[no-untyped-def]
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = [PROD_WEB, ORCIN]
    settings.CORS_ALLOWED_ORIGIN_REGEXES = []


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        (PROD_WEB, True),
        (ORCIN, True),
        (OLD_FRONTEND, False),
        ("https://linkloom-frontend-git-main-team.vercel.app", False),
        ("https://linkloom-orcin-git-main-team.vercel.app", False),
        ("https://evil.example.com", False),
        ("https://linkloom.burntstack.in.evil.com", False),
        ("https://linkloom-orcin.vercel.app.evil.com", False),
        ("http://linkloom.burntstack.in", False),
        ("http://linkloom-orcin.vercel.app", False),
    ],
)
@pytest.mark.django_db
def test_cors_origins(cors: None, origin: str, allowed: bool) -> None:
    resp = Client().options("/v1/campaigns/", HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET")
    assert (resp.headers.get("Access-Control-Allow-Origin") == origin) is allowed


def test_default_cors_and_csrf_trusted_origins_include_burntstack_and_exclude_legacy(
    settings,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import importlib
    import os

    from config.settings import base

    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("CSRF_TRUSTED_ORIGINS", raising=False)
    monkeypatch.setattr(base.environ.Env, "read_env", staticmethod(lambda *a, **kw: None))
    reloaded = importlib.reload(base)
    try:
        assert PROD_WEB in reloaded.CORS_ALLOWED_ORIGINS
        assert ORCIN in reloaded.CORS_ALLOWED_ORIGINS
        assert OLD_FRONTEND not in reloaded.CORS_ALLOWED_ORIGINS
        assert PROD_WEB in reloaded.CSRF_TRUSTED_ORIGINS
        assert PROD_API in reloaded.CSRF_TRUSTED_ORIGINS
        assert ORCIN in reloaded.CSRF_TRUSTED_ORIGINS
        assert OLD_FRONTEND not in reloaded.CSRF_TRUSTED_ORIGINS
    finally:
        # Restore module state with existing environment
        os.environ.setdefault("DATABASE_URL", "")
        importlib.reload(base)
