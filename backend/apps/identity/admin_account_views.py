import logging
import secrets
from datetime import timedelta
from typing import Any
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status as http_status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.campaigns.models import Bid, BidStatus, Campaign, ModerationStatus
from apps.core.audit import record_audit
from apps.core.exceptions import Conflict, Forbidden, NotFound
from apps.identity.admin_account_serializers import (
    AdminAccountActionResult,
    AdminAccountUserOutput,
    AdminCreateAccountInput,
    AdminCreateAccountResult,
    AdminDeleteAccountInput,
    AdminDeleteAccountResult,
    AdminKycDirectApproveInput,
    AdminKycDirectApproveResult,
    AdminKycRemindInput,
    AdminKycRemindResult,
    AdminPasswordResetInput,
    AdminPasswordResetResult,
    AdminReactivateAccountInput,
    AdminSessionOutput,
    AdminSessionsRevokeResult,
    AdminSuperAdminDeleteInput,
    AdminSuspendAccountInput,
)
from apps.identity.admin_accounts import admin_create_account, mask_destination
from apps.identity.models import (
    AdminRole,
    OtpChallenge,
    OtpChannel,
    OtpPurpose,
    Role,
    User,
    UserStatus,
)
from apps.identity.permissions import RequireAdminRoles
from apps.identity.services import (
    _assert_no_open_obligations,
    _hash_code,
    admin_set_password,
    delete_or_anonymise_user,
    super_admin_delete_user,
)
from apps.notifications.services import notify

logger = logging.getLogger(__name__)


def _resolve_user_id(user_id: UUID) -> UUID:
    """Resolve user_id from a User ID, Creator ID, Brand ID, or VerificationRequest ID."""
    if User.objects.filter(pk=user_id).exists():
        return user_id
    from apps.creators.models import Creator

    creator_user_id = Creator.objects.filter(pk=user_id).values_list("user_id", flat=True).first()
    if creator_user_id:
        return creator_user_id
    from apps.brands.models import Brand

    brand_user_id = Brand.objects.filter(pk=user_id).values_list("owner_id", flat=True).first()
    if brand_user_id:
        return brand_user_id
    from apps.kyc.models import VerificationRequest

    vr_user_id = VerificationRequest.objects.filter(pk=user_id).values_list("user_id", flat=True).first()
    if vr_user_id:
        return vr_user_id
    return user_id


@extend_schema(tags=["Admin - Users"])
class AdminSuspendAccountView(APIView):
    """Suspend a user account, revoke sessions, clear featured status if creator, and hide live campaigns if brand."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminSuspendAccountInput, responses={200: AdminAccountActionResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        user_id = _resolve_user_id(user_id)
        input_serializer = AdminSuspendAccountInput(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        reason = input_serializer.validated_data["reason"]
        note = input_serializer.validated_data.get("note", "")

        with transaction.atomic():
            user = (
                User.objects.select_for_update(of=("self",))
                .select_related("creator", "brand")
                .filter(pk=user_id)
                .first()
            )
            if user is None:
                raise NotFound("User not found.")

            if user.status == UserStatus.SUSPENDED:
                raise Conflict("User is already suspended.", code="ALREADY_SUSPENDED")

            user.status = UserStatus.SUSPENDED
            user.save(update_fields=["status", "updated_at"])

            # Invalidate all active sessions
            tokens = OutstandingToken.objects.filter(user=user).exclude(blacklistedtoken__isnull=False)
            for t in tokens:
                BlacklistedToken.objects.get_or_create(token=t)

            # Side effects
            if user.role == Role.CREATOR and hasattr(user, "creator") and user.creator:
                user.creator.featured = False
                user.creator.featured_order = 0
                user.creator.save(update_fields=["featured", "featured_order", "updated_at"])
                Bid.objects.filter(creator=user.creator, status=BidStatus.PENDING).update(
                    status=BidStatus.HELD, updated_at=timezone.now()
                )

            elif user.role == Role.BRAND and hasattr(user, "brand") and user.brand:
                live_campaigns = Campaign.objects.filter(brand=user.brand, moderation_status=ModerationStatus.LIVE)
                for camp in live_campaigns:
                    camp.moderation_status = ModerationStatus.HIDDEN
                    camp.moderation_reason = f"Account suspended: {reason}"
                    camp.save(update_fields=["moderation_status", "moderation_reason", "updated_at"])
                    Bid.objects.filter(campaign=camp, status=BidStatus.PENDING).update(
                        status=BidStatus.HELD, updated_at=timezone.now()
                    )

            from apps.core.public_cache import invalidate

            invalidate()

            audit_detail = {"reason": reason, "role": user.role}
            if note:
                audit_detail["note"] = note

            audit = record_audit(
                admin=request.user,
                action="account.suspend",
                target=user,
                detail=audit_detail,
            )

            notify(
                user_id=user.id,
                type="account_suspended",
                title="Account Suspended",
                body=f"Your account has been suspended: {reason}",
                data={"reason": reason},
            )

            return Response(
                {
                    "user": AdminAccountUserOutput(user).data,
                    "audit": audit,
                }
            )


@extend_schema(tags=["Admin - Users"])
class AdminReactivateAccountView(APIView):
    """Reactivate a suspended user account."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminReactivateAccountInput, responses={200: AdminAccountActionResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        user_id = _resolve_user_id(user_id)
        input_serializer = AdminReactivateAccountInput(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        reason = input_serializer.validated_data.get("reason", "")
        note = input_serializer.validated_data.get("note", "")

        with transaction.atomic():
            user = User.objects.select_for_update(of=("self",)).filter(pk=user_id).first()
            if user is None:
                raise NotFound("User not found.")

            if user.status == UserStatus.ACTIVE:
                raise Conflict("User is already active.", code="ALREADY_ACTIVE")

            user.status = UserStatus.ACTIVE
            user.save(update_fields=["status", "updated_at"])

            from apps.core.public_cache import invalidate

            invalidate()

            audit_detail = {"reason": reason, "role": user.role}
            if note:
                audit_detail["note"] = note

            audit = record_audit(
                admin=request.user,
                action="account.reactivate",
                target=user,
                detail=audit_detail,
            )

            notify(
                user_id=user.id,
                type="account_reactivated",
                title="Account Reactivated",
                body="Your account has been reactivated.",
                data={},
            )

            return Response(
                {
                    "user": AdminAccountUserOutput(user).data,
                    "audit": audit,
                }
            )


@extend_schema(tags=["Admin - Users"])
class AdminPasswordResetView(APIView):
    """Reset a user's password directly (when password/newPassword is sent) or send a 30-min reset code."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminPasswordResetInput, responses={200: AdminPasswordResetResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        user_id = _resolve_user_id(user_id)
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            raise NotFound("User not found.")
        if user.role == Role.ADMIN or user.is_staff:
            # An admin's password plus first-time authenticator setup is a full admin sign-in, so letting one admin
            # set another's password would hand over that account (and its role).
            raise Forbidden(
                "Admin passwords can't be reset here. The admin uses 'Forgot password' or a super admin "
                "re-runs grant_admin.",
                code="ADMIN_ACCOUNT_PROTECTED",
            )

        input_serializer = AdminPasswordResetInput(data=request.data if request.data else {}, context={"user": user})
        input_serializer.is_valid(raise_exception=True)
        reason = input_serializer.validated_data.get("reason", "")
        note = input_serializer.validated_data.get("note", "")
        direct_password = input_serializer.validated_data.get("_resolved_password")

        if direct_password:
            audit = admin_set_password(
                admin=request.user,
                target_user=user,
                password=direct_password,
                reason=reason,
                note=note,
            )
            return Response(
                {
                    "sentTo": mask_destination(user.email or user.phone),
                    "expiresAt": None,
                    "expiresInMinutes": 0,
                    "message": "Password reset successfully.",
                    "audit": audit,
                }
            )

        destination = user.email or user.phone
        channel = OtpChannel.EMAIL if user.email else OtpChannel.SMS
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = timezone.now() + timedelta(minutes=30)

        with transaction.atomic():
            # Invalidate prior reset challenges
            OtpChallenge.objects.filter(
                destination__iexact=destination,
                purpose=OtpPurpose.PASSWORD_RESET,
                consumed_at__isnull=True,
            ).delete()

            challenge = OtpChallenge(
                channel=channel,
                destination=destination,
                purpose=OtpPurpose.PASSWORD_RESET,
                expires_at=expires_at,
            )
            challenge.code_hash = _hash_code(challenge.id, code)
            challenge.save()

            audit_detail: dict[str, Any] = {
                "destination": mask_destination(destination),
                "expiresInMinutes": 30,
            }
            if reason:
                audit_detail["reason"] = reason
            if note:
                audit_detail["note"] = note

            audit = record_audit(
                admin=request.user,
                action="account.password_reset",
                target=user,
                detail=audit_detail,
            )

            notify(
                user_id=user.id,
                type="password_reset_initiated",
                title="Password Reset Initiated",
                body="An administrator has initiated a password reset for your account.",
                data={"expiresInMinutes": 30},
            )

            # Dispatch email or SMS if configured
            if channel == OtpChannel.EMAIL and user.email:
                from apps.identity.providers import send_email_otp

                try:
                    send_email_otp(user.email, code)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to send password reset email for user %s: %s", user.pk, exc)
            elif channel == OtpChannel.SMS and user.phone:
                from apps.identity.providers import send_sms_otp

                try:
                    send_sms_otp(user.phone, code)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to send password reset SMS for user %s: %s", user.pk, exc)

            return Response(
                {
                    "sentTo": mask_destination(destination),
                    "expiresAt": expires_at.isoformat(),
                    "expiresInMinutes": 30,
                    "message": "Password reset initiated successfully.",
                    "audit": audit,
                }
            )


@extend_schema(tags=["Admin - Users"])
class AdminSessionsListView(APIView):
    """List active sessions (outstanding JWT tokens) for a specific user."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(responses={200: AdminSessionOutput(many=True)})
    def get(self, request: Request, user_id: UUID) -> Response:
        user_id = _resolve_user_id(user_id)
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            raise NotFound("User not found.")

        tokens = (
            OutstandingToken.objects.filter(user=user).exclude(blacklistedtoken__isnull=False).order_by("-created_at")
        )
        return Response(AdminSessionOutput(tokens, many=True).data)


@extend_schema(tags=["Admin - Users"])
class AdminSessionsRevokeView(APIView):
    """Revoke/blacklist all active sessions for a specific user."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=None, responses={200: AdminSessionsRevokeResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        user_id = _resolve_user_id(user_id)
        with transaction.atomic():
            user = User.objects.select_for_update(of=("self",)).filter(pk=user_id).first()
            if user is None:
                raise NotFound("User not found.")

            tokens = list(OutstandingToken.objects.filter(user=user).exclude(blacklistedtoken__isnull=False))
            revoked_count = 0
            for t in tokens:
                BlacklistedToken.objects.get_or_create(token=t)
                revoked_count += 1

            audit = record_audit(
                admin=request.user,
                action="account.sessions_invalidate",
                target=user,
                detail={"revokedCount": revoked_count},
            )

            return Response(
                {
                    "revokedCount": revoked_count,
                    "audit": audit,
                }
            )


def _handle_delete_or_anonymise(request: Request, user_id: UUID, *, forced_mode: str | None = None) -> Response:
    resolved_id = _resolve_user_id(user_id)
    user = User.objects.filter(pk=resolved_id).first()
    if user is None:
        raise NotFound("User not found.")

    inp = AdminDeleteAccountInput(data=request.data or {})
    inp.is_valid(raise_exception=True)
    v = inp.validated_data
    mode = forced_mode or v.get("mode", "auto")
    if mode != "anonymise":
        # Same guard as DELETE /admin/users/<id>/: no deleting with an open order or money in escrow.
        _assert_no_open_obligations(user)
    result = delete_or_anonymise_user(
        user=user,
        admin=request.user,
        mode=mode,
        reason=v.get("reason", ""),
        note=v.get("note", ""),
    )
    return Response(
        {
            "outcome": result["outcome"],
            "deletedUserId": result["deletedUserId"],
            "user": AdminAccountUserOutput(result["user"]).data if result["user"] else None,
            "audit": result["audit"],
        }
    )


@extend_schema(tags=["Admin - Users"])
class AdminDeleteAccountView(APIView):
    """Delete an account cleanly (or anonymise when orders/payments exist). Super admin only, like
    DELETE /admin/users/<id>/; Trust & Safety use /anonymise/, which keeps the history."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN)]

    @extend_schema(request=AdminDeleteAccountInput, responses={200: AdminDeleteAccountResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        return _handle_delete_or_anonymise(request, user_id)

    @extend_schema(responses={200: AdminDeleteAccountResult})
    def delete(self, request: Request, user_id: UUID) -> Response:
        return _handle_delete_or_anonymise(request, user_id)


@extend_schema(tags=["Admin - Users"])
class AdminSuperAdminUserDeleteView(APIView):
    """Delete a user account (strictly super_admin, requires reason, blocks open obligations)."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN)]
    http_method_names = ["delete", "options", "head"]

    @extend_schema(request=AdminSuperAdminDeleteInput, responses={204: None})
    def delete(self, request: Request, user_id: UUID) -> Response:
        raw_body = request.data
        if hasattr(raw_body, "dict"):
            payload: dict[str, Any] = raw_body.dict()
        elif isinstance(raw_body, dict):
            payload = dict(raw_body)
        else:
            payload = {}

        if "reason" not in payload:
            fallback_reason = request.query_params.get("reason")
            if fallback_reason is None:
                fallback_reason = request.headers.get("X-Reason")
            if fallback_reason is not None:
                payload["reason"] = fallback_reason

        inp = AdminSuperAdminDeleteInput(data=payload)
        inp.is_valid(raise_exception=True)

        resolved_id = _resolve_user_id(user_id)
        super_admin_delete_user(
            raw_id=user_id,
            resolved_user_id=resolved_id,
            admin=request.user,
            reason=inp.validated_data["reason"],
            idempotency_key=(request.headers.get("Idempotency-Key") or "").strip(),
        )
        return Response(status=http_status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Admin - Users"])
class AdminAnonymiseAccountView(APIView):
    """Anonymise and deactivate a user account while preserving financial/order history."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminDeleteAccountInput, responses={200: AdminDeleteAccountResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        return _handle_delete_or_anonymise(request, user_id, forced_mode="anonymise")


@extend_schema(tags=["Admin - Users"])
class AdminKycRemindView(APIView):
    """Send a KYC reminder (in-app, email, SMS) to a creator or brand without blocking their account."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminKycRemindInput, responses={200: AdminKycRemindResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        from apps.kyc.services import send_verification_outbound
        from apps.notifications.views import NotificationOutput

        resolved_id = _resolve_user_id(user_id)
        inp = AdminKycRemindInput(data=request.data or {})
        inp.is_valid(raise_exception=True)
        raw_message = inp.validated_data.get("message", "").strip()
        reason = inp.validated_data.get("reason", "").strip()
        note = inp.validated_data.get("note", "").strip()
        final_message = (
            raw_message or reason or "Please complete your KYC verification to keep your account up to date."
        )

        title = "KYC Verification Reminder"
        notify_data: dict[str, Any] = {"message": final_message}
        if reason:
            notify_data["reason"] = reason

        with transaction.atomic():
            user = User.objects.filter(pk=resolved_id).first()
            if user is None:
                raise NotFound("User not found.")

            detail: dict[str, Any] = {"message": final_message}
            if reason:
                detail["reason"] = reason
            if note:
                detail["note"] = note
            audit = record_audit(
                admin=request.user,
                action="verification.remind",
                target=user,
                detail=detail,
            )
            notif = notify(
                user_id=user.id,
                type="kyc_reminder",
                title=title,
                body=final_message,
                data=notify_data,
            )

        send_verification_outbound(user, title, final_message)
        return Response(
            {
                "user": AdminAccountUserOutput(user).data,
                "message": final_message,
                "notification": NotificationOutput(notif).data,
                "audit": audit,
            }
        )


@extend_schema(tags=["Admin - Users"])
class AdminKycDirectApproveView(APIView):
    """Directly verify a user's KYC without uploaded documents (super_admin only)."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN)]

    @extend_schema(request=AdminKycDirectApproveInput, responses={200: AdminKycDirectApproveResult})
    def post(self, request: Request, user_id: UUID) -> Response:
        from apps.kyc.models import KycProfile, KycStatus, VerificationRequest, VerificationStatus
        from apps.kyc.services import _kind_of, approval_side_effects, send_verification_outbound

        resolved_id = _resolve_user_id(user_id)
        inp = AdminKycDirectApproveInput(data=request.data or {})
        inp.is_valid(raise_exception=True)
        reason = inp.validated_data.get("reason", "").strip()
        note = inp.validated_data.get("note", "").strip()

        now = timezone.now()
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=resolved_id).first()
            if user is None:
                raise NotFound("User not found.")

            kyc, _ = KycProfile.objects.select_for_update().get_or_create(user=user)
            kyc.status = KycStatus.VERIFIED
            kyc.pan_verified = kyc.pan_done
            kyc.bank_verified = kyc.bank_done
            kyc.rejection_reason = ""
            kyc.review_message = ""
            kyc.requested_items = []
            kyc.reviewed_at = now
            kyc.reviewed_by = request.user
            kyc.save(
                update_fields=[
                    "status",
                    "pan_verified",
                    "bank_verified",
                    "rejection_reason",
                    "review_message",
                    "requested_items",
                    "reviewed_at",
                    "reviewed_by",
                    "updated_at",
                ]
            )

            kind = _kind_of(user)
            open_vrs = list(
                VerificationRequest.objects.select_for_update().filter(
                    user=user,
                    status__in=[VerificationStatus.PENDING, VerificationStatus.INFO_REQUESTED],
                )
            )
            for vr in open_vrs:
                vr.status = VerificationStatus.APPROVED
                vr.decided_at = now
                vr.decided_by = request.user
                vr.decision_reason = reason
                vr.decision_note = note
                vr.save(
                    update_fields=[
                        "status",
                        "decided_at",
                        "decided_by",
                        "decision_reason",
                        "decision_note",
                        "updated_at",
                    ]
                )

            checks = open_vrs[0].checks if open_vrs else []
            approval_side_effects(kind=kind, user_id=user.id, checks=checks)

            detail: dict[str, Any] = {"kycId": str(kyc.id), "direct": True}
            if reason:
                detail["reason"] = reason
            if note:
                detail["note"] = note
            audit = record_audit(
                admin=request.user,
                action="verification.approve_direct",
                target=user,
                detail=detail,
            )

        title = "KYC Verified"
        body = "Your KYC verification has been approved."
        notify(
            user_id=user.id,
            type="kyc_verified",
            title=title,
            body=body,
            data={"direct": True},
        )
        send_verification_outbound(user, title, body)
        return Response(
            {
                "user": AdminAccountUserOutput(user).data,
                "kycStatus": kyc.status,
                "audit": audit,
            }
        )


@extend_schema(tags=["Admin - Users"])
class AdminCreateAccountView(APIView):
    """POST: create a creator or brand account (super admin only). KYC and business checks stay not-started."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN)]
    throttle_scope = "writes"

    @extend_schema(request=AdminCreateAccountInput, responses={201: AdminCreateAccountResult})
    def post(self, request: Request) -> Response:
        inp = AdminCreateAccountInput(data=request.data)
        inp.is_valid(raise_exception=True)
        created = admin_create_account(admin=request.user, data=inp.validated_data)
        user = created.user
        return Response(
            {
                "userId": str(user.pk),
                "profileId": created.profile_id,
                "accountType": user.role,
                "email": user.email,
                "inviteSentTo": mask_destination(user.email) if created.invite_expires_at else None,
                "inviteExpiresAt": created.invite_expires_at.isoformat() if created.invite_expires_at else None,
            },
            status=http_status.HTTP_201_CREATED,
        )
