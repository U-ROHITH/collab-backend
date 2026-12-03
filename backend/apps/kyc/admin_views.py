import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import record_audit
from apps.core.exceptions import Conflict, NotFound
from apps.identity.models import AdminRole
from apps.identity.permissions import RequireAdminRoles
from apps.kyc.admin_serializers import (
    BRAND_REQUEST_INFO_KEYS,
    CREATOR_REQUEST_INFO_KEYS,
    AdminVerificationActionResult,
    AdminVerificationDetailOutput,
    AdminVerificationListOutput,
    AdminVerificationRejectInput,
    AdminVerificationRequestInfoInput,
)
from apps.kyc.brand_kyc import mark_reviewed
from apps.kyc.models import (
    KycStatus,
    VerificationKind,
    VerificationRequest,
    VerificationStatus,
)
from apps.kyc.services import approval_side_effects, send_verification_outbound
from apps.notifications.services import notify

logger = logging.getLogger(__name__)


@extend_schema(tags=["Admin - Verifications"])
class AdminVerificationListView(APIView):
    """List verification requests sorted by SLA urgency with status/kind counts."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(
        parameters=[
            OpenApiParameter("kind", str, description="Filter by kind: creator or brand", required=False),
            OpenApiParameter(
                "status",
                str,
                description="Filter by status: pending, approved, rejected, info_requested",
                required=False,
            ),
            OpenApiParameter("limit", int, description="Page limit (default: 20, max: 100)", required=False),
            OpenApiParameter("cursor", str, description="Pagination cursor (optional ID or offset)", required=False),
        ],
        responses={200: AdminVerificationListOutput(many=True)},
    )
    def get(self, request: Request) -> Response:
        qs = VerificationRequest.objects.select_related("user", "user__creator", "user__brand")

        # Filters
        kind = request.query_params.get("kind")
        if kind and kind in VerificationKind.values:
            qs = qs.filter(kind=kind)

        status_param = request.query_params.get("status")
        if status_param and status_param in VerificationStatus.values:
            qs = qs.filter(status=status_param)

        # Urgency sorting: pending requests ordered by sla_due_at asc; others by -submitted_at
        qs = qs.order_by("sla_due_at", "-submitted_at")

        # Meta counts
        all_qs = VerificationRequest.objects.all()
        counts = {
            "total": all_qs.count(),
            "pending": all_qs.filter(status=VerificationStatus.PENDING).count(),
            "approved": all_qs.filter(status=VerificationStatus.APPROVED).count(),
            "rejected": all_qs.filter(status=VerificationStatus.REJECTED).count(),
            "info_requested": all_qs.filter(status=VerificationStatus.INFO_REQUESTED).count(),
            "creator": all_qs.filter(kind=VerificationKind.CREATOR).count(),
            "brand": all_qs.filter(kind=VerificationKind.BRAND).count(),
        }

        # Pagination limit
        try:
            limit = min(max(int(request.query_params.get("limit", 20)), 1), 100)
        except ValueError:
            limit = 20

        items = list(qs[:limit])
        serialized_data = AdminVerificationListOutput(items, many=True).data

        return Response(
            {
                "success": True,
                "data": serialized_data,
                "error": None,
                "meta": {
                    "counts": counts,
                    "total": qs.count(),
                    "limit": limit,
                },
            }
        )


@extend_schema(tags=["Admin - Verifications"])
class AdminVerificationDetailView(APIView):
    """Retrieve full details of a specific verification request."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(responses={200: AdminVerificationDetailOutput})
    def get(self, request: Request, verification_id: UUID) -> Response:
        vr = (
            VerificationRequest.objects.select_related(
                "user", "user__creator", "user__brand", "kyc_profile", "kyc_profile__id_document", "decided_by"
            )
            .filter(pk=verification_id)
            .first()
        )
        if vr is None:
            raise NotFound("Verification request not found.")
        return Response(AdminVerificationDetailOutput(vr).data)


def _decide(
    request: Request,
    verification_id: UUID,
    *,
    vr_status: str,
    kyc_changes: dict[str, Any],
    audit_action: str,
    audit_detail: dict[str, Any],
    notification: dict[str, Any],
    vr_changes: dict[str, Any] | None = None,
    before_save: Callable[[VerificationRequest], None] | None = None,
    after_save: Callable[[VerificationRequest], None] | None = None,
) -> Response:
    """One decision on an open verification request: lock it, update it and the KYC profile, audit, notify."""
    now = timezone.now()
    with transaction.atomic():
        vr = (
            VerificationRequest.objects.select_for_update()
            .select_related("user", "kyc_profile")
            .filter(pk=verification_id)
            .first()
        )
        if vr is None:
            raise NotFound("Verification request not found.")
        if vr.status not in (VerificationStatus.PENDING, VerificationStatus.INFO_REQUESTED):
            raise Conflict("Verification request has already been decided.", code="ALREADY_DECIDED")
        if before_save:
            before_save(vr)
        for field, value in {
            "status": vr_status,
            "decided_at": now,
            "decided_by": request.user,
            **(vr_changes or {}),
        }.items():
            setattr(vr, field, value)
        vr.save()
        kyc = vr.kyc_profile
        for field, value in {"reviewed_at": now, "reviewed_by": request.user, **kyc_changes}.items():
            setattr(kyc, field, value)
        kyc.save()
        if after_save:
            after_save(vr)
        audit = record_audit(
            admin=request.user,
            action=audit_action,
            target=f"verification:{vr.id}",
            detail={"user_id": str(vr.user_id), **audit_detail},
        )
    title = notification.get("title", "KYC Verification Update")
    body = notification.get("body", "")
    notif_data = {"verificationId": str(vr.id), **notification.pop("data", {})}
    notify(user_id=vr.user_id, data=notif_data, **notification)
    send_verification_outbound(vr.user, title, body)
    return Response({"verification": AdminVerificationDetailOutput(vr).data, "audit": audit})


def _no_blocking_checks(vr: VerificationRequest) -> None:
    if any(c.get("blocking") is True for c in vr.checks or []):
        raise Conflict("Verification has blocking checks that must be resolved.", code="VERIFICATION_BLOCKED")


def _on_approved(vr: VerificationRequest) -> None:
    mark_reviewed(vr.kyc_profile, approved=True)
    approval_side_effects(kind=vr.kind, user_id=vr.user_id, checks=vr.checks)


@extend_schema(tags=["Admin - Verifications"])
class AdminVerificationApproveView(APIView):
    """Approve a verification request if no automated check blocks it."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=None, responses={200: AdminVerificationActionResult})
    def post(self, request: Request, verification_id: UUID) -> Response:
        return _decide(
            request,
            verification_id,
            vr_status=VerificationStatus.APPROVED,
            kyc_changes={
                "status": KycStatus.VERIFIED,
                "rejection_reason": "",
                "review_message": "",
                "requested_items": [],
            },
            before_save=_no_blocking_checks,
            after_save=_on_approved,
            audit_action="verification.approve",
            audit_detail={},
            notification={
                "type": "kyc_verified",
                "title": "KYC Verified",
                "body": "Your KYC verification has been approved.",
            },
        )


@extend_schema(tags=["Admin - Verifications"])
class AdminVerificationRejectView(APIView):
    """Reject a verification request with a mandatory reason."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminVerificationRejectInput, responses={200: AdminVerificationActionResult})
    def post(self, request: Request, verification_id: UUID) -> Response:
        data = AdminVerificationRejectInput(data=request.data)
        data.is_valid(raise_exception=True)
        reason, note = data.validated_data["reason"], data.validated_data.get("note", "")
        return _decide(
            request,
            verification_id,
            vr_status=VerificationStatus.REJECTED,
            vr_changes={"decision_reason": reason, "decision_note": note},
            kyc_changes={
                "status": KycStatus.REJECTED,
                "rejection_reason": reason,
                "review_message": reason,
                "pan_verified": False,
                "bank_verified": False,
            },
            audit_action="verification.reject",
            audit_detail={"reason": reason, "note": note},
            notification={
                "type": "kyc_rejected",
                "title": "KYC Verification Rejected",
                "body": reason,
                "data": {"reason": reason},
            },
        )


@extend_schema(tags=["Admin - Verifications"])
class AdminVerificationRequestInfoView(APIView):
    """Ask the applicant for more items; marks KYC rejected with reason and reopens requested steps."""

    permission_classes = [RequireAdminRoles(AdminRole.TRUST_SAFETY)]

    @extend_schema(request=AdminVerificationRequestInfoInput, responses={200: AdminVerificationActionResult})
    def post(self, request: Request, verification_id: UUID) -> Response:
        data = AdminVerificationRequestInfoInput(data=request.data)
        data.is_valid(raise_exception=True)
        items, message = data.validated_data["items"], data.validated_data["message"]

        def _validate_items_for_kind(vr: VerificationRequest) -> None:
            allowed = CREATOR_REQUEST_INFO_KEYS if vr.kind == VerificationKind.CREATOR else BRAND_REQUEST_INFO_KEYS
            invalid = [item for item in items if item not in allowed]
            if invalid:
                raise serializers.ValidationError(
                    {"items": [f"Invalid step key(s) for {vr.kind}: {', '.join(invalid)}."]}
                )

        kyc_changes: dict[str, Any] = {
            "status": KycStatus.REJECTED,
            "rejection_reason": message[:300],
            "requested_items": items,
            "review_message": message,
        }
        if "pan" in items:
            kyc_changes["pan_verified"] = False
        if "bank" in items:
            kyc_changes["bank_verified"] = False

        return _decide(
            request,
            verification_id,
            vr_status=VerificationStatus.INFO_REQUESTED,
            before_save=_validate_items_for_kind,
            vr_changes={"requested_items": items, "decision_reason": message, "decision_note": message},
            kyc_changes=kyc_changes,
            audit_action="verification.request_info",
            audit_detail={"items": items, "message": message},
            notification={
                "type": "kyc_rejected",
                "title": "Additional KYC Information Requested",
                "body": message,
                "data": {"reason": message, "items": items, "message": message},
            },
        )
