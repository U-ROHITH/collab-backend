from typing import Any

from rest_framework import serializers

from apps.core.serializers import StrictSerializer
from apps.identity.models import Role, User
from apps.identity.serializers import check_new_password
from apps.kyc.admin_serializers import AdminAuditOutput


class AdminSuspendAccountInput(StrictSerializer):
    reason = serializers.CharField(min_length=4, max_length=500)
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminReactivateAccountInput(StrictSerializer):
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminPasswordResetInput(StrictSerializer):
    password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, write_only=True, trim_whitespace=False
    )
    newPassword = serializers.CharField(  # noqa: N815
        max_length=128, required=False, allow_blank=True, write_only=True, trim_whitespace=False
    )
    confirmPassword = serializers.CharField(  # noqa: N815
        max_length=128, required=False, allow_blank=True, write_only=True, trim_whitespace=False
    )
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        pw = attrs.get("newPassword") or attrs.get("password")
        if pw:
            confirm = attrs.get("confirmPassword") or pw
            check_new_password({"password": pw, "confirmPassword": confirm}, self.context.get("user"), required=True)
            attrs["_resolved_password"] = pw
        return attrs


class AdminDeleteAccountInput(StrictSerializer):
    mode = serializers.ChoiceField(choices=["auto", "delete", "anonymise"], required=False, default="auto")
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminSuperAdminDeleteInput(StrictSerializer):
    reason = serializers.CharField(required=True, allow_blank=False, max_length=500)


class AdminKycRemindInput(StrictSerializer):
    message = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminKycDirectApproveInput(StrictSerializer):
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class AdminKycRemindResult(serializers.Serializer):
    user = serializers.DictField()
    message = serializers.CharField()
    notification = serializers.DictField(required=False)
    audit = AdminAuditOutput()


class AdminKycDirectApproveResult(serializers.Serializer):
    user = serializers.DictField()
    kycStatus = serializers.CharField()  # noqa: N815
    audit = AdminAuditOutput()


class AdminAccountUserOutput(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField(allow_null=True)
    phone = serializers.CharField(allow_null=True)
    role = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    adminRole = serializers.CharField(source="admin_role", allow_null=True)  # noqa: N815


class AdminAccountActionResult(serializers.Serializer):
    user = AdminAccountUserOutput()
    audit = AdminAuditOutput()


class AdminDeleteAccountResult(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=["deleted", "anonymised"])
    deletedUserId = serializers.CharField()  # noqa: N815
    user = AdminAccountUserOutput(allow_null=True)
    audit = AdminAuditOutput()


class AdminSessionOutput(serializers.Serializer):
    id = serializers.IntegerField()
    jti = serializers.CharField()
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815
    expiresAt = serializers.DateTimeField(source="expires_at")  # noqa: N815


class AdminSessionsRevokeResult(serializers.Serializer):
    revokedCount = serializers.IntegerField()  # noqa: N815
    audit = AdminAuditOutput()


class AdminPasswordResetResult(serializers.Serializer):
    sentTo = serializers.CharField(required=False, allow_null=True)  # noqa: N815
    expiresAt = serializers.DateTimeField(required=False, allow_null=True)  # noqa: N815
    message = serializers.CharField()
    expiresInMinutes = serializers.IntegerField()  # noqa: N815
    audit = AdminAuditOutput()


class AdminCreateAccountInput(StrictSerializer):
    """POST /v1/admin/users/: a creator or brand account created by a super admin."""

    accountType = serializers.ChoiceField(choices=[Role.CREATOR, Role.BRAND])  # noqa: N815
    fullName = serializers.CharField(max_length=120)  # noqa: N815
    brandName = serializers.CharField(max_length=120, required=False, allow_blank=True)  # noqa: N815
    email = serializers.EmailField(max_length=254)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    sendInvite = serializers.BooleanField()  # noqa: N815
    password = serializers.CharField(
        max_length=128, min_length=8, required=False, allow_blank=True, write_only=True, trim_whitespace=False
    )
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")
    profile = serializers.JSONField(
        required=False,
        help_text="Onboarding details: the creator fields of PATCH /v1/creators/me/ (plus packages) or the brand "
        "fields of PATCH /v1/brands/me/. Field errors come back under details.profile.<field>.",
    )

    def validate_email(self, value: str) -> str:
        return value.strip().lower()

    def validate_phone(self, value: str | None) -> str | None:
        from apps.core.exceptions import DomainError
        from apps.identity.services import normalize_phone

        if not value or not value.strip():
            return None
        try:
            return normalize_phone(value)
        except DomainError as exc:
            raise serializers.ValidationError(exc.message) from None

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError

        from apps.identity.serializers import _APP_PASSWORD_VALIDATORS

        attrs["fullName"] = attrs["fullName"].strip()
        if not attrs["fullName"]:
            raise serializers.ValidationError({"fullName": ["Enter a name."]})
        if attrs["accountType"] == Role.BRAND and not (attrs.get("brandName") or "").strip():
            raise serializers.ValidationError({"brandName": ["Enter the brand name."]})
        attrs["brandName"] = (attrs.get("brandName") or "").strip()
        password = attrs.get("password") or ""
        if attrs["sendInvite"]:
            if password:
                raise serializers.ValidationError({"password": ["Leave the password out when sending an invite."]})
        else:
            if not password:
                raise serializers.ValidationError({"password": ["Enter a password, or send an invite instead."]})
            candidate = User(email=attrs["email"], full_name=attrs["fullName"])
            try:
                validate_password(password, user=candidate, password_validators=_APP_PASSWORD_VALIDATORS)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"password": list(exc.messages)}) from None
        if "profile" in attrs:
            self._validate_profile(attrs)
        return attrs

    @staticmethod
    def _validate_profile(attrs: dict[str, Any]) -> None:
        from apps.identity.admin_account_profile import validate_profile

        raw = attrs["profile"]
        try:
            profile = validate_profile(attrs["accountType"], raw)
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"profile": exc.detail}) from None
        profile_phone = profile.get("phone")
        if profile_phone:
            if not attrs.get("phone"):
                attrs["phone"] = profile_phone
            elif attrs["phone"] != profile_phone:
                raise serializers.ValidationError(
                    {"profile": {"phone": ["This differs from the account's mobile number. Enter the same number."]}}
                )
        attrs["profile"] = profile
        attrs["_profileRaw"] = raw


class AdminCreateAccountResult(serializers.Serializer):
    userId = serializers.UUIDField()  # noqa: N815
    profileId = serializers.UUIDField()  # noqa: N815
    accountType = serializers.CharField()  # noqa: N815
    email = serializers.EmailField()
    inviteSentTo = serializers.CharField(allow_null=True)  # noqa: N815
    inviteExpiresAt = serializers.DateTimeField(allow_null=True)  # noqa: N815
