"""The onboarding "profile" a super admin enters with POST /v1/admin/users/.

Checked with the same serializers as PATCH /v1/creators/me/ and PATCH /v1/brands/me/, limited to the
onboarding fields: anything that marks an account verified (brand business check, KYC, follower
verification) is not accepted here and stays with the verification desk.
"""

from typing import Any

from rest_framework import serializers

from apps.identity.models import Role

CREATOR_PROFILE_FIELDS = frozenset(
    {
        "displayName",
        "bio",
        "location",
        "languages",
        "categories",
        "dob",
        "gender",
        "phone",
        "primaryPlatform",
        "instagram",
        "youtube",
        "upiId",
        "packages",
        "portfolio",
    }
)
BRAND_PROFILE_FIELDS = frozenset(
    {
        "name",
        "contactName",
        "email",
        "phone",
        "legalName",
        "industry",
        "website",
        "about",
        "gstin",
        "stateCode",
        "billingAddress",
        "city",
        "instagram",
        "linkedin",
    }
)
MAX_PACKAGES = 10


def _admin_package_input() -> type[serializers.Serializer]:
    from apps.creators.serializers import PackageInput

    class AdminPackageInput(PackageInput):
        """PackageInput, except a left-out "deliverables" falls back to the package title."""

        deliverables = serializers.CharField(max_length=200, required=False, allow_blank=True)

        def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
            attrs = super().validate(attrs)
            if not (attrs.get("deliverables") or "").strip():
                attrs["deliverables"] = attrs["title"]
            return attrs

    return AdminPackageInput


def _unknown_fields(raw: dict[str, Any], allowed: frozenset[str]) -> dict[str, list[str]]:
    return {key: ["Unknown field."] for key in raw if key not in allowed}


def _youtube_url_as_handle(raw: dict[str, Any]) -> dict[str, Any]:
    """The console sends youtube.url next to the handle; the profile keeps the handle (the URL is built from it)."""
    youtube = raw.get("youtube")
    if not isinstance(youtube, dict) or "url" not in youtube:
        return raw
    youtube = dict(youtube)
    url = youtube.pop("url")
    if not youtube.get("handle") and isinstance(url, str) and url.strip():
        youtube["handle"] = url
    return {**raw, "youtube": youtube}


def _validate_creator(raw: dict[str, Any]) -> dict[str, Any]:
    from apps.creators.serializers import CreatorProfileInput

    errors: dict[str, Any] = _unknown_fields(raw, CREATOR_PROFILE_FIELDS)
    raw = _youtube_url_as_handle(raw)
    profile_raw = {k: v for k, v in raw.items() if k in CREATOR_PROFILE_FIELDS and k != "packages"}

    profile = CreatorProfileInput(data=profile_raw, partial=True, context={"user": None})
    if not profile.is_valid():
        errors.update(profile.errors)

    packages_raw = raw.get("packages", [])
    packages: list[dict[str, Any]] = []
    if not isinstance(packages_raw, list):
        errors["packages"] = ["Expected a list of packages."]
    elif len(packages_raw) > MAX_PACKAGES:
        errors["packages"] = [f"Add at most {MAX_PACKAGES} packages."]
    elif packages_raw:
        package_input = _admin_package_input()(data=packages_raw, many=True)
        if package_input.is_valid():
            packages = [dict(p) for p in package_input.validated_data]
        else:
            errors["packages"] = package_input.errors

    if errors:
        raise serializers.ValidationError(errors)
    return {**profile.validated_data, "packages": packages}


def _validate_brand(raw: dict[str, Any]) -> dict[str, Any]:
    from apps.brands.serializers import BrandInput

    errors: dict[str, Any] = _unknown_fields(raw, BRAND_PROFILE_FIELDS)
    brand_raw = {k: v for k, v in raw.items() if k in BRAND_PROFILE_FIELDS}
    if "city" in brand_raw:
        brand_raw["location"] = brand_raw.pop("city")

    brand = BrandInput(data=brand_raw, partial=True, context={"user": None})
    if not brand.is_valid():
        brand_errors = dict(brand.errors)
        if "location" in brand_errors:
            brand_errors["city"] = brand_errors.pop("location")
        errors.update(brand_errors)

    if errors:
        raise serializers.ValidationError(errors)
    return dict(brand.validated_data)


def validate_profile(account_type: str, raw: Any) -> dict[str, Any]:
    """Validated profile data, or a ValidationError whose detail maps profile field names to messages."""
    if not isinstance(raw, dict):
        raise serializers.ValidationError("Expected an object with the onboarding details.")
    if account_type == Role.BRAND:
        return _validate_brand(raw)
    return _validate_creator(raw)


def save_profile(*, account_type: str, profile: Any, data: dict[str, Any]) -> None:
    """Write the validated profile onto the new creator or brand. Runs inside the account-create transaction."""
    from apps.brands.services import update_brand
    from apps.creators import services as creator_services

    data = dict(data)
    data.pop("phone", None)  # already the account's number (set when the user was created)
    if account_type == Role.BRAND:
        if data:
            update_brand(brand=profile, data=data)
        return
    packages = data.pop("packages", [])
    if data:
        creator_services.update_creator_profile(creator=profile, data=data)
    for package in packages:
        creator_services.create_package(creator=profile, data=package)


def audit_copy(raw: dict[str, Any]) -> dict[str, Any]:
    """The profile as entered, for the account.create audit entry, with the UPI ID masked."""
    from apps.kyc.services import mask_upi

    copy = dict(raw)
    if copy.get("upiId"):
        copy["upiId"] = mask_upi(str(copy["upiId"]))
    return copy
