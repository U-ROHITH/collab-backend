"""Short-lived HMAC-signed URLs for creator avatars and brand logos."""

import base64
import hashlib
import hmac
import time
from urllib.parse import parse_qs, urlencode, urlparse

from django.conf import settings

_SIGNING_PURPOSE = "collab-media-v1"


def media_signing_key() -> bytes:
    key = getattr(settings, "MEDIA_SIGNING_KEY", "") or settings.SECRET_KEY
    return key.encode("utf-8")


def media_ttl_seconds() -> int:
    return int(getattr(settings, "MEDIA_SIGNED_URL_TTL_SECONDS", 3600))


def _encode_target(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def decode_signed_target(token: str) -> str | None:
    if not token:
        return None
    pad = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + pad).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
    if not (raw.startswith("https://") or raw.startswith("http://")):
        return None
    return raw


def _compute_sig(encoded_target: str, exp: int) -> str:
    payload = f"{_SIGNING_PURPOSE}:{encoded_target}:{exp}".encode()
    return hmac.new(media_signing_key(), payload, hashlib.sha256).hexdigest()


def sign_media_url(raw_url: str | None, *, ttl_seconds: int | None = None, now: int | None = None) -> str | None:
    """Return a time-limited HMAC-signed URL (/v1/media/signed/?u=...&exp=...&sig=...) for an avatar or brand logo."""
    url = (raw_url or "").strip()
    if not url:
        return None
    ttl = media_ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
    ts = int(time.time()) if now is None else int(now)
    exp = ts + max(0, ttl)
    encoded = _encode_target(url)
    sig = _compute_sig(encoded, exp)
    base = (getattr(settings, "PUBLIC_API_BASE_URL", "") or "").rstrip("/")
    query = urlencode({"u": encoded, "exp": str(exp), "sig": sig})
    return f"{base}/v1/media/signed/?{query}"


class MediaSignatureError(Exception):
    def __init__(self, message: str, *, code: str, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def verify_signed_media(*, encoded_target: str, exp_raw: str, sig: str, now: int | None = None) -> tuple[str, int]:
    """Validate HMAC signature and expiration timestamp. Returns (target_url, remaining_ttl_seconds)."""
    if not encoded_target or not exp_raw or not sig:
        raise MediaSignatureError("Invalid signed media URL.", code="MEDIA_SIGNATURE_INVALID", status_code=403)
    try:
        exp = int(exp_raw)
    except ValueError:
        raise MediaSignatureError(
            "Invalid media expiration timestamp.", code="MEDIA_SIGNATURE_INVALID", status_code=403
        ) from None

    expected = _compute_sig(encoded_target, exp)
    if not hmac.compare_digest(expected, sig):
        raise MediaSignatureError(
            "Invalid or tampered media signature.", code="MEDIA_SIGNATURE_INVALID", status_code=403
        )

    ts = int(time.time()) if now is None else int(now)
    remaining = exp - ts
    if remaining <= 0:
        raise MediaSignatureError("Signed media URL has expired.", code="MEDIA_URL_EXPIRED", status_code=403)

    target = decode_signed_target(encoded_target)
    if target is None:
        raise MediaSignatureError("Invalid media target.", code="MEDIA_TARGET_INVALID", status_code=400)
    return target, remaining


def unwrap_signed_media_url(raw_url: str) -> str | None:
    """If raw_url is our own HMAC-signed /v1/media/signed/?... URL, verify signature and return the underlying URL.

    Returns None when raw_url is not a /v1/media/signed/ URL. Raises MediaSignatureError if tampered or malformed.
    """
    parsed = urlparse((raw_url or "").strip())
    if parsed.path.rstrip("/") != "/v1/media/signed":
        return None
    params = parse_qs(parsed.query)
    encoded = (params.get("u") or [""])[0]
    exp_raw = (params.get("exp") or [""])[0]
    sig = (params.get("sig") or [""])[0]
    if not encoded or not exp_raw or not sig:
        raise MediaSignatureError("Invalid signed media URL.", code="MEDIA_SIGNATURE_INVALID", status_code=403)
    try:
        exp = int(exp_raw)
    except ValueError:
        raise MediaSignatureError(
            "Invalid media expiration timestamp.", code="MEDIA_SIGNATURE_INVALID", status_code=403
        ) from None
    expected = _compute_sig(encoded, exp)
    if not hmac.compare_digest(expected, sig):
        raise MediaSignatureError(
            "Invalid or tampered media signature.", code="MEDIA_SIGNATURE_INVALID", status_code=403
        )
    target = decode_signed_target(encoded)
    if target is None:
        raise MediaSignatureError("Invalid media target.", code="MEDIA_TARGET_INVALID", status_code=400)
    return target


def clean_submitted_media_url(value: str | None, *, max_length: int = 500) -> str:
    """Validate and unwrap an avatar/logo URL from PATCH input (https:// or signed /v1/media/signed/)."""
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.core.validators import URLValidator
    from rest_framework import serializers

    if not value:
        return ""
    cleaned = value.strip()
    if not cleaned:
        return ""
    try:
        unwrapped = unwrap_signed_media_url(cleaned)
    except MediaSignatureError:
        raise serializers.ValidationError("Invalid signed image URL.") from None
    if unwrapped is not None:
        if len(unwrapped) > max_length:
            raise serializers.ValidationError(f"Ensure this value has at most {max_length} characters.")
        try:
            URLValidator(schemes=["https", "http"])(unwrapped)
        except DjangoValidationError:
            raise serializers.ValidationError("Use an https:// image URL.") from None
        return unwrapped
    if len(cleaned) > max_length:
        raise serializers.ValidationError(f"Ensure this value has at most {max_length} characters.")
    try:
        URLValidator(schemes=["https"])(cleaned)
    except DjangoValidationError:
        raise serializers.ValidationError("Use an https:// image URL.") from None
    return cleaned
