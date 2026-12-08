"""WebSocket origin check that trusts the same frontends as the REST API.

Channels' AllowedHostsOriginValidator compares the browser's Origin with ALLOWED_HOSTS, the backend's own domains.
Frontends on other domains (the Vercel deployment and its previews) were refused even though the REST API (CORS)
accepts them, so their pages never got live updates. Allowed here: exact CORS_ALLOWED_ORIGINS, CORS regexes, and
ALLOWED_HOSTS (the old rule, kept so same-site pages keep working).
"""

import re
from typing import Any
from urllib.parse import ParseResult

from channels.security.websocket import OriginValidator
from django.conf import settings


def _origin(parsed: ParseResult) -> str:
    default_port = {"https": 443, "http": 80}.get(parsed.scheme)
    port = f":{parsed.port}" if parsed.port and parsed.port != default_port else ""
    return f"{parsed.scheme}://{(parsed.hostname or '').lower()}{port}"


class FrontendOriginValidator(OriginValidator):
    def __init__(self, application: Any) -> None:
        super().__init__(application, [])

    def valid_origin(self, parsed_origin: ParseResult | None) -> bool:
        # Read per connection (a set lookup), so settings overrides apply.
        if parsed_origin is not None and parsed_origin.hostname:
            origin = _origin(parsed_origin)
            cors = {o.rstrip("/").lower() for o in settings.CORS_ALLOWED_ORIGINS}
            if (
                getattr(settings, "CORS_ALLOW_ALL_ORIGINS", False)
                or origin in cors
                or any(re.match(r, origin) for r in settings.CORS_ALLOWED_ORIGIN_REGEXES)
            ):
                return True
        self.allowed_origins = list(settings.ALLOWED_HOSTS)
        return super().valid_origin(parsed_origin)
