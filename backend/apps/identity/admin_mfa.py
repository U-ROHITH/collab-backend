"""Admin authenticator (TOTP) enrolment and reset, and the admin team list."""

from base64 import b32encode
from typing import Any
from uuid import UUID

from django.db import transaction
from django_otp.plugins.otp_totp.models import TOTPDevice
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from apps.core.exceptions import Conflict, Forbidden, NotFound
from apps.core.serializers import StrictSerializer
from apps.identity.models import AdminRole, Role, User
from apps.identity.permissions import IsAdminUser, RequireAdminRoles
from apps.identity.serializers import AdminUserOutput
from apps.identity.services import (
    AuthInvalid,
    OtpInvalid,
    complete_admin_login,
    record_audit,
    revoke_all_sessions,
    verify_admin_mfa_token,
)

PENDING_DEVICE = "pending"


def _client_ip(request: Request) -> str | None:
    return BaseThrottle().get_ident(request) or None


def _secret_payload(device: TOTPDevice) -> dict[str, str]:
    """Shown once, only to the admin enrolling: the base32 key and the otpauth:// URL for a QR code."""
    return {"secret": b32encode(device.bin_key).decode(), "otpauthUrl": device.config_url}


def _new_pending_device(user: User) -> TOTPDevice:
    TOTPDevice.objects.filter(user=user, confirmed=False).delete()
    return TOTPDevice.objects.create(user=user, name=PENDING_DEVICE, confirmed=False)


def _confirm_pending(user: User, code: str) -> None:
    """Check the code against the not-yet-confirmed key, then make it the admin's only authenticator."""
    with transaction.atomic():
        pending = TOTPDevice.objects.select_for_update().filter(user=user, confirmed=False).first()
        if pending is None:
            raise Conflict("Start the authenticator setup first.", code="MFA_SETUP_NOT_STARTED")
        if not pending.verify_token(code):
            raise OtpInvalid("That code doesn't match. Check the time on your phone and try again.")
        TOTPDevice.objects.filter(user=user, confirmed=True).delete()
        pending.confirmed = True
        pending.name = "default"
        pending.save(update_fields=["confirmed", "name"])


def has_mfa(user: User) -> bool:
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


# --- First-time setup (during sign-in, before any aal2 token exists) ---------------------------------


class MfaSetupInput(StrictSerializer):
    mfaToken = serializers.CharField()  # noqa: N815


class MfaSetupConfirmInput(StrictSerializer):
    mfaToken = serializers.CharField()  # noqa: N815
    code = serializers.RegexField(r"^\d{6}$")


class MfaSecretOutput(serializers.Serializer):
    secret = serializers.CharField()
    otpauthUrl = serializers.CharField()  # noqa: N815


@extend_schema(tags=["Admin - Auth"])
class AdminMfaSetupView(APIView):
    """POST {mfaToken} -> {secret, otpauthUrl}. Only for an admin with no authenticator yet
    (sign-in answered mfaSetupRequired: true). Calling it again replaces the unconfirmed key."""

    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]
    throttle_scope = "login"

    @extend_schema(request=MfaSetupInput, responses=MfaSecretOutput)
    def post(self, request: Request) -> Response:
        data = MfaSetupInput(data=request.data)
        data.is_valid(raise_exception=True)
        user = verify_admin_mfa_token(data.validated_data["mfaToken"])
        if has_mfa(user):
            raise Conflict("An authenticator is already set up. Sign in with its code.", code="MFA_ALREADY_SET_UP")
        device = _new_pending_device(user)
        record_audit(admin=user, action="admin.mfa_setup_started", target=user, detail={"ip": _client_ip(request)})
        return Response(_secret_payload(device))


@extend_schema(tags=["Admin - Auth"])
class AdminMfaSetupConfirmView(APIView):
    """POST {mfaToken, code} -> {access, refresh, user}. Confirms the new authenticator and signs in."""

    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]
    throttle_scope = "login"

    @extend_schema(request=MfaSetupConfirmInput)
    def post(self, request: Request) -> Response:
        data = MfaSetupConfirmInput(data=request.data)
        data.is_valid(raise_exception=True)
        user = verify_admin_mfa_token(data.validated_data["mfaToken"])
        if has_mfa(user):
            raise Conflict("An authenticator is already set up. Sign in with its code.", code="MFA_ALREADY_SET_UP")
        _confirm_pending(user, data.validated_data["code"])
        record_audit(admin=user, action="admin.mfa_enrolled", target=user, detail={"ip": _client_ip(request)})
        result = complete_admin_login(user, ip=_client_ip(request), method="totp")
        return Response({"access": result.access, "refresh": result.refresh, "user": AdminUserOutput(user).data})


# --- Reset by the admin (signed in) ------------------------------------------------------------------


class MfaResetInput(StrictSerializer):
    password = serializers.CharField(max_length=128, trim_whitespace=False)
    code = serializers.RegexField(r"^\d{6}$", help_text="A current code from the authenticator being replaced.")


class MfaCodeInput(StrictSerializer):
    code = serializers.RegexField(r"^\d{6}$")


@extend_schema(tags=["Admin - Auth"])
class AdminMfaResetView(APIView):
    """POST {password, code} -> {secret, otpauthUrl}. Starts moving to a new phone; the old authenticator keeps
    working until /mfa/reset/confirm/ succeeds."""

    permission_classes = [IsAdminUser]
    throttle_scope = "login"

    @extend_schema(request=MfaResetInput, responses=MfaSecretOutput)
    def post(self, request: Request) -> Response:
        data = MfaResetInput(data=request.data)
        data.is_valid(raise_exception=True)
        user = request.user
        if not user.check_password(data.validated_data["password"]):
            raise AuthInvalid()
        current = TOTPDevice.objects.filter(user=user, confirmed=True).first()
        if current is None or not current.verify_token(data.validated_data["code"]):
            record_audit(admin=user, action="admin.mfa_failed", target=user, detail={"ip": _client_ip(request)})
            raise OtpInvalid("Invalid or expired 2FA code.")
        device = _new_pending_device(user)
        record_audit(admin=user, action="admin.mfa_reset_started", target=user, detail={"ip": _client_ip(request)})
        return Response(_secret_payload(device))


@extend_schema(tags=["Admin - Auth"])
class AdminMfaResetConfirmView(APIView):
    """POST {code} (from the new authenticator) -> {mfaEnabled: true}. The old authenticator stops working."""

    permission_classes = [IsAdminUser]
    throttle_scope = "login"

    @extend_schema(request=MfaCodeInput)
    def post(self, request: Request) -> Response:
        data = MfaCodeInput(data=request.data)
        data.is_valid(raise_exception=True)
        _confirm_pending(request.user, data.validated_data["code"])
        record_audit(
            admin=request.user, action="admin.mfa_reset", target=request.user, detail={"ip": _client_ip(request)}
        )
        return Response({"mfaEnabled": True})


# --- Team ------------------------------------------------------------------------------------------


class AdminTeamMemberOutput(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    adminRole = serializers.CharField(source="admin_role", allow_null=True)  # noqa: N815
    mfaEnabled = serializers.SerializerMethodField()  # noqa: N815
    lastLoginAt = serializers.DateTimeField(source="last_login", allow_null=True)  # noqa: N815

    class Meta:
        model = User
        fields = ("id", "name", "email", "adminRole", "mfaEnabled", "lastLoginAt", "status")

    def get_name(self, obj: User) -> str:
        return obj.full_name or (obj.email or "").split("@")[0]

    def get_mfaEnabled(self, obj: User) -> bool:  # noqa: N802
        return obj.id in self.context.get("mfa_ids", set())


def _admins() -> Any:
    return User.objects.filter(role=Role.ADMIN, is_staff=True)


@extend_schema(tags=["Admin - Team"])
class AdminTeamListView(APIView):
    """GET -> every admin: id, name, email, adminRole, mfaEnabled, lastLoginAt."""

    permission_classes = [IsAdminUser]

    @extend_schema(responses=AdminTeamMemberOutput(many=True))
    def get(self, request: Request) -> Response:
        admins = list(_admins().order_by("email"))
        mfa_ids = set(TOTPDevice.objects.filter(user__in=admins, confirmed=True).values_list("user_id", flat=True))
        data = AdminTeamMemberOutput(admins, many=True, context={"mfa_ids": mfa_ids}).data
        return Response(data)


class AdminActionReasonInput(StrictSerializer):
    reason = serializers.CharField(min_length=4, max_length=500)
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")


@extend_schema(tags=["Admin - Team"])
class AdminTeamMfaResetView(APIView):
    """POST {reason, note?} (super admin): remove another admin's authenticator (lost phone) and sign them out.
    They set up a new one at their next sign-in."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN)]

    @extend_schema(request=AdminActionReasonInput, responses={200: None})
    def post(self, request: Request, admin_id: UUID) -> Response:
        data = AdminActionReasonInput(data=request.data)
        data.is_valid(raise_exception=True)
        target = _admins().filter(pk=admin_id).first()
        if target is None:
            raise NotFound("Admin not found.")
        if target.pk == request.user.pk:
            raise Forbidden("Use /admin/auth/mfa/reset/ to replace your own authenticator.", code="SELF_MFA_RESET")
        with transaction.atomic():
            TOTPDevice.objects.filter(user=target).delete()
            revoke_all_sessions(target)
            detail = {"reason": data.validated_data["reason"]}
            if data.validated_data["note"]:
                detail["note"] = data.validated_data["note"]
            audit = record_audit(admin=request.user, action="admin.mfa_cleared", target=target, detail=detail)
        return Response({"id": str(target.pk), "mfaEnabled": False, "audit": audit})
