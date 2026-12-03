from typing import Any

from rest_framework import serializers

from apps.core.serializers import StrictSerializer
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

