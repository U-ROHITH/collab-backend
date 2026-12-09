"""Brand Instagram handle: stored and shown as the bare username (no "@", no profile link)."""

import re

from rest_framework import serializers

from apps.creators.serializers import normalize_handle

INSTAGRAM_USERNAME = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def instagram_username(value: object) -> str:
    """Bare username for display: "@x", "https://instagram.com/x/" and "x" all give "x"."""
    return normalize_handle("instagram", value) if isinstance(value, str) else ""


def clean_instagram_username(value: object) -> str:
    """Input check: blank clears it; otherwise 1-30 letters, numbers, "." or "_" (a pasted link or "@" is fine)."""
    raw = value.strip() if isinstance(value, str) else ""
    if not raw:
        return ""
    username = instagram_username(raw)
    if not INSTAGRAM_USERNAME.fullmatch(username):
        raise serializers.ValidationError(
            "Enter an Instagram username: up to 30 letters, numbers, full stops or underscores."
        )
    return username
