import re
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from rest_framework import serializers

from apps.brands.handles import clean_instagram_username, instagram_username
from apps.brands.models import Brand, BrandList, CartItem
from apps.core.media import clean_submitted_media_url, sign_media_url
from apps.core.serializers import StrictSerializer, UsageRightsSerializer
from apps.creators.serializers import CreatorCardOutput, PackageOutput

_PAN = re.compile(r"^[A-Z]{5}\d{4}[A-Z]$")
_CIN = re.compile(r"^[LU][0-9]{5}[A-Z]{2}[0-9]{4}[A-Z]{3}[0-9]{6}$")


class BrandBriefSerializer(serializers.ModelSerializer):
    userId = serializers.UUIDField(source="owner_id", read_only=True)  # noqa: N815
    logoUrl = serializers.SerializerMethodField()  # noqa: N815
    accountStatus = serializers.CharField(source="owner.status", read_only=True)  # noqa: N815
    instagram = serializers.SerializerMethodField()

    class Meta:
        model = Brand
        fields = ("id", "userId", "name", "logoUrl", "instagram", "accountStatus")

    def get_instagram(self, obj: Brand) -> str:
        return instagram_username(obj.instagram)

    def get_logoUrl(self, obj: Brand) -> str | None:  # noqa: N802
        return sign_media_url(obj.logo_url)


class BrandOutput(serializers.ModelSerializer):
    userId = serializers.UUIDField(source="owner_id", read_only=True)  # noqa: N815
    email = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    about = serializers.CharField(allow_blank=True)
    location = serializers.CharField(allow_blank=True)
    contactName = serializers.CharField(source="contact_name", allow_blank=True)  # noqa: N815
    contactRole = serializers.CharField(source="contact_role", allow_blank=True)  # noqa: N815
    legalName = serializers.CharField(source="legal_name")  # noqa: N815
    stateCode = serializers.CharField(source="state_code")  # noqa: N815
    billingAddress = serializers.SerializerMethodField()  # noqa: N815
    billingEmail = serializers.SerializerMethodField()  # noqa: N815
    instagram = serializers.SerializerMethodField(help_text='Bare username, e.g. "mirevo.skin"; "" when not set.')
    linkedin = serializers.CharField(allow_blank=True)
    twitter = serializers.SerializerMethodField()
    youtube = serializers.SerializerMethodField()
    facebook = serializers.SerializerMethodField()
    socials = serializers.SerializerMethodField()
    socialLinks = serializers.SerializerMethodField()  # noqa: N815
    # The same logo under every name the frontend reads.
    logoUrl = serializers.SerializerMethodField(method_name="get_logo")  # noqa: N815
    avatarUrl = serializers.SerializerMethodField(method_name="get_logo")  # noqa: N815
    logo_url = serializers.SerializerMethodField(method_name="get_logo")
    avatar_url = serializers.SerializerMethodField(method_name="get_logo")
    avatar = serializers.SerializerMethodField(method_name="get_logo")
    image = serializers.SerializerMethodField(method_name="get_logo")
    companyPan = serializers.SerializerMethodField()  # noqa: N815
    cin = serializers.CharField(allow_blank=True, allow_null=True)
    gstinStatus = serializers.CharField(source="gstin_status")  # noqa: N815
    regVerified = serializers.BooleanField(source="reg_verified")  # noqa: N815
    signatoryName = serializers.CharField(source="signatory_name", allow_blank=True, allow_null=True)  # noqa: N815
    signatoryDesignation = serializers.CharField(  # noqa: N815
        source="signatory_designation", allow_blank=True, allow_null=True
    )

    class Meta:
        model = Brand
        fields = (
            "id",
            "userId",
            "email",
            "phone",
            "name",
            "about",
            "location",
            "contactName",
            "contactRole",
            "website",
            "industry",
            "instagram",
            "linkedin",
            "twitter",
            "youtube",
            "facebook",
            "socials",
            "socialLinks",
            "logoUrl",
            "avatarUrl",
            "logo_url",
            "avatar_url",
            "avatar",
            "image",
            "legalName",
            "gstin",
            "stateCode",
            "billingAddress",
            "billingEmail",
            "companyPan",
            "cin",
            "gstinStatus",
            "regVerified",
            "signatoryName",
            "signatoryDesignation",
        )

    def get_companyPan(self, obj: Brand) -> str | None:  # noqa: N802
        if not obj.company_pan:
            return None
        return f"XXXXXX{obj.company_pan[-4:]}"

    def get_logo(self, obj: Brand) -> str | None:
        return sign_media_url(obj.logo_url)

    def get_billingAddress(self, obj: Brand) -> Any:  # noqa: N802
        if isinstance(obj.billing_address, dict) and "raw" in obj.billing_address:
            return obj.billing_address["raw"]
        return obj.billing_address

    def get_billingEmail(self, obj: Brand) -> str:  # noqa: N802
        if isinstance(obj.billing_address, dict):
            return obj.billing_address.get("email") or obj.email or getattr(obj.owner, "email", "") or ""
        return obj.email or getattr(obj.owner, "email", "") or ""

    def get_email(self, obj: Brand) -> str | None:
        return obj.email or (obj.owner.email if obj.owner else None)

    def get_phone(self, obj: Brand) -> str | None:
        return obj.phone or (obj.owner.phone if obj.owner else None)

    def _extra_socials(self, obj: Brand) -> dict[str, Any]:
        return obj.social_links if isinstance(obj.social_links, dict) else {}

    def get_instagram(self, obj: Brand) -> str:
        return instagram_username(obj.instagram)

    def get_twitter(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("twitter") or "")

    def get_youtube(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("youtube") or "")

    def get_facebook(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("facebook") or "")

    def get_socials(self, obj: Brand) -> dict[str, Any]:
        combined = {k: v for k, v in self._extra_socials(obj).items() if v}
        if obj.instagram:
            combined["instagram"] = instagram_username(obj.instagram)
        if obj.linkedin:
            combined["linkedin"] = obj.linkedin
        return combined

    def get_socialLinks(self, obj: Brand) -> dict[str, Any]:  # noqa: N802
        return self.get_socials(obj)


class BrandInput(StrictSerializer):
    name = serializers.CharField(max_length=120, required=False)
    about = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)
    location = serializers.CharField(max_length=120, required=False, allow_blank=True, allow_null=True)
    contactName = serializers.CharField(max_length=120, required=False, allow_blank=True, allow_null=True)  # noqa: N815
    contactRole = serializers.CharField(max_length=80, required=False, allow_blank=True, allow_null=True)  # noqa: N815
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    website = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    industry = serializers.CharField(max_length=80, required=False, allow_blank=True)
    category = serializers.CharField(max_length=80, required=False, allow_blank=True)
    legalName = serializers.CharField(max_length=200, required=False, allow_blank=True)  # noqa: N815
    gstin = serializers.CharField(max_length=20, required=False, allow_blank=True)
    stateCode = serializers.CharField(max_length=10, required=False, allow_blank=True)  # noqa: N815
    billingAddress = serializers.JSONField(required=False)  # noqa: N815
    billingEmail = serializers.EmailField(required=False, allow_blank=True, allow_null=True)  # noqa: N815
    instagram = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    linkedin = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    twitter = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    youtube = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    facebook = serializers.CharField(max_length=300, required=False, allow_blank=True, allow_null=True)
    socials = serializers.DictField(
        child=serializers.CharField(max_length=300, allow_blank=True), required=False, allow_null=True
    )
    socialLinks = serializers.DictField(  # noqa: N815
        child=serializers.CharField(max_length=300, allow_blank=True), required=False, allow_null=True
    )
    logoUrl = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)  # noqa: N815
    logo = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)
    avatarUrl = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)  # noqa: N815
    logoUploadId = serializers.UUIDField(required=False, allow_null=True)  # noqa: N815
    companyPan = serializers.CharField(max_length=10, required=False, allow_blank=True)  # noqa: N815
    cin = serializers.CharField(max_length=21, required=False, allow_blank=True)
    gstinStatus = serializers.CharField(max_length=20, required=False, allow_blank=True)  # noqa: N815
    regVerified = serializers.BooleanField(required=False)  # noqa: N815
    signatoryName = serializers.CharField(max_length=120, required=False, allow_blank=True)  # noqa: N815
    signatoryDesignation = serializers.CharField(max_length=80, required=False, allow_blank=True)  # noqa: N815

    def validate_website(self, value: str | None) -> str:
        val = (value or "").strip()
        if not val:
            return ""
        if not (val.startswith("http://") or val.startswith("https://")):
            val = f"https://{val}"
        try:
            URLValidator()(val)
        except DjangoValidationError:
            raise serializers.ValidationError("Enter a valid URL.") from None
        return val

    def validate_companyPan(self, value: str) -> str:  # noqa: N802
        val = value.strip().upper()
        if val and not _PAN.match(val):
            raise serializers.ValidationError("Enter a valid 10-character PAN (e.g. AABCB1234F).")
        return val

    def validate_cin(self, value: str) -> str:
        val = value.strip().upper()
        if val and not _CIN.match(val):
            raise serializers.ValidationError("Enter a valid 21-character CIN (e.g. U12345MH2020PTC123456).")
        return val

    def validate_phone(self, value: str | None) -> str:
        from apps.identity.services import normalize_phone

        return normalize_phone(value or "")

    def validate_instagram(self, value: str | None) -> str:
        return clean_instagram_username(value)

    def validate_logoUrl(self, value: str | None) -> str:  # noqa: N802
        return clean_submitted_media_url(value)

    def validate_logo(self, value: str | None) -> str:
        return clean_submitted_media_url(value)

    def validate_avatarUrl(self, value: str | None) -> str:  # noqa: N802
        return clean_submitted_media_url(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        user = self.context.get("user")
        if user is not None and not getattr(user, "phone", None) and "phone" not in attrs:
            raise serializers.ValidationError({"phone": ["Mobile number is required."]})
        for text_key in ("about", "location", "contactName", "contactRole"):
            if text_key in attrs and attrs[text_key] is None:
                attrs[text_key] = ""
        for map_key in ("socials", "socialLinks"):
            links = attrs.get(map_key)
            if isinstance(links, dict) and "instagram" in links:
                try:
                    attrs[map_key] = {**links, "instagram": clean_instagram_username(links["instagram"])}
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({map_key: {"instagram": exc.detail}}) from None
        return attrs


class ListOutput(serializers.ModelSerializer):
    creatorCount = serializers.IntegerField(source="creator_count", read_only=True)  # noqa: N815

    class Meta:
        model = BrandList
        fields = ("id", "name", "creatorCount")


class ListDetailOutput(serializers.ModelSerializer):
    creators = serializers.SerializerMethodField()

    class Meta:
        model = BrandList
        fields = ("id", "name", "creators")

    def get_creators(self, obj: BrandList) -> list[dict[str, Any]]:
        from apps.identity.models import UserStatus

        items = obj.items.select_related("creator", "creator__user")
        active_creators = [i.creator for i in items if not i.creator.user or i.creator.user.status == UserStatus.ACTIVE]
        return CreatorCardOutput(active_creators, many=True).data


class ListInput(StrictSerializer):
    name = serializers.CharField(max_length=80)


class ListAddCreatorInput(StrictSerializer):
    creatorId = serializers.UUIDField()  # noqa: N815


class CartItemOutput(serializers.ModelSerializer):
    package = PackageOutput()
    creator = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = ("id", "package", "creator", "brief")

    def get_creator(self, obj: CartItem) -> dict[str, Any]:
        c = obj.package.creator
        avatar_url = sign_media_url(c.avatar_url)
        return {
            "id": str(c.id),
            "displayName": c.display_name,
            "avatarUrl": avatar_url,
            "avatar_url": avatar_url,
            "avatar": avatar_url,
            "image": avatar_url,
        }


class CartAddInput(StrictSerializer):
    packageId = serializers.UUIDField()  # noqa: N815
    brief = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class CheckoutInput(StrictSerializer):
    usageRights = UsageRightsSerializer()  # noqa: N815


class HiddenCreatorsInput(StrictSerializer):
    creatorIds = serializers.ListField(child=serializers.UUIDField(), max_length=500)  # noqa: N815
