"""Strict serializers: DRF silently ignores unknown fields; we reject them (anti mass-assignment)."""

import re
from collections.abc import Mapping
from typing import Any

from rest_framework import serializers

UTR_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
UTR_12_DIGITS_RE = re.compile(r"^\d{12}$")
UPI_VPA_RE = re.compile(r"^[a-zA-Z0-9._-]{2,256}@[a-zA-Z0-9.-]{2,64}$")


def normalize_upi_id(value: Any, *, required: bool = False) -> str:
    """Trim whitespace, normalize case, and validate a UPI VPA."""
    cleaned = str(value or "").strip().lower()
    if not cleaned:
        if required:
            raise serializers.ValidationError("Enter a valid UPI ID (e.g. name@okicici).")
        return ""
    if not UPI_VPA_RE.fullmatch(cleaned):
        raise serializers.ValidationError("Enter a valid UPI ID (e.g. name@okicici).")
    return cleaned


def normalize_utr(value: Any) -> str:
    """Normalize and validate an admin UTR / bank transaction reference."""
    cleaned = str(value or "").strip().upper()
    if not UTR_RE.fullmatch(cleaned):
        raise serializers.ValidationError("Enter a valid UTR (6-64 alphanumeric characters, '-' or '_').")
    return cleaned


def normalize_12_digit_utr(value: Any) -> str:
    """Normalize and strictly validate a 12-digit UPI UTR."""
    cleaned = str(value or "").strip()
    if not UTR_12_DIGITS_RE.fullmatch(cleaned):
        raise serializers.ValidationError("Enter a valid 12-digit UTR number.")
    return cleaned


def format_inr_amount(paise: int) -> str:
    """Format paise cleanly in whole rupees or 2 decimal places (without ₹ symbol)."""
    if paise % 100 == 0:
        return str(paise // 100)
    return f"{paise / 100:.2f}"


def serialize_admin_user_summary(user: Any) -> dict[str, Any] | None:
    """Account metadata block shared by Super Admin creator and brand detail endpoints."""
    if not user:
        return None
    return {
        "id": str(user.id),
        "email": user.email,
        "fullName": user.full_name or "",
        "phone": user.phone or None,
        "dateJoined": user.date_joined,
        "lastLogin": user.last_login,
    }


class StrictMixin:
    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, Mapping):
            fields = self.fields  # type: ignore[attr-defined]
            writable = {name for name, f in fields.items() if not f.read_only}
            bad = sorted(set(data) - writable)
            if bad:
                raise serializers.ValidationError({k: ["Unknown or read-only field."] for k in bad})
        return super().to_internal_value(data)  # type: ignore[misc]


class StrictSerializer(StrictMixin, serializers.Serializer):
    pass


class HttpsURLField(serializers.URLField):
    """Only https URLs. The server never fetches these (no SSRF surface)."""

    def to_internal_value(self, data: Any) -> str:
        value = super().to_internal_value(data)
        if not value.lower().startswith("https://"):
            raise serializers.ValidationError("Only https:// URLs are allowed.")
        return value


class MoneyField(serializers.IntegerField):
    """Integer paise. Bounds: ₹1 .. ₹1 crore."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("min_value", 100)
        kwargs.setdefault("max_value", 1_000_000_000)
        super().__init__(**kwargs)


class UsageRightsSerializer(StrictSerializer):
    DURATIONS = ("perpetual", "12m", "6m", "3m")
    CHANNELS = ("paid_ads", "organic_social", "website")

    duration = serializers.ChoiceField(choices=DURATIONS)
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=CHANNELS), allow_empty=False, max_length=len(CHANNELS)
    )
    exclusivity = serializers.BooleanField()
    exclusivityCategory = serializers.CharField(max_length=80, required=False, allow_blank=True)  # noqa: N815
    territory = serializers.CharField(max_length=80)

    def validate_channels(self, value: list[str]) -> list[str]:
        return sorted(set(value))
