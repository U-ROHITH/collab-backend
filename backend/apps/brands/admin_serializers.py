from datetime import timedelta
from typing import Any

from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework import serializers

from apps.brands.models import Brand
from apps.campaigns.models import Campaign, ModerationStatus
from apps.core.query import count_by
from apps.core.serializers import serialize_admin_user_summary


class AdminBrandListOutput(serializers.ModelSerializer):
    userId = serializers.UUIDField(source="owner_id", read_only=True)  # noqa: N815
    email = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    legalName = serializers.CharField(source="legal_name", allow_blank=True)  # noqa: N815
    logoUrl = serializers.SerializerMethodField()  # noqa: N815
    regVerified = serializers.BooleanField(source="reg_verified")  # noqa: N815
    kycStatus = serializers.SerializerMethodField()  # noqa: N815
    status = serializers.SerializerMethodField()
    userStatus = serializers.SerializerMethodField()  # noqa: N815
    suspension = serializers.SerializerMethodField()
    campaignsCount = serializers.SerializerMethodField()  # noqa: N815
    postingSpike = serializers.SerializerMethodField()  # noqa: N815
    reportsCount = serializers.SerializerMethodField()  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = Brand
        fields = (
            "id",
            "userId",
            "email",
            "phone",
            "name",
            "legalName",
            "logoUrl",
            "website",
            "industry",
            "gstin",
            "regVerified",
            "kycStatus",
            "status",
            "userStatus",
            "suspension",
            "campaignsCount",
            "postingSpike",
            "reportsCount",
            "createdAt",
        )

    def get_logoUrl(self, obj: Brand) -> str | None:  # noqa: N802
        from apps.core.media import sign_media_url

        return sign_media_url(obj.logo_url)

    def get_email(self, obj: Brand) -> str | None:
        return obj.email or (obj.owner.email if obj.owner else None)

    def get_phone(self, obj: Brand) -> str | None:
        return obj.phone or (obj.owner.phone if obj.owner else None)

    def get_kycStatus(self, obj: Brand) -> str:  # noqa: N802
        from apps.kyc.services import status_of

        return status_of(obj.owner)

    def get_status(self, obj: Brand) -> str:
        return obj.owner.status if obj.owner else "active"

    def get_userStatus(self, obj: Brand) -> str:  # noqa: N802
        return obj.owner.status if obj.owner else "active"

    def get_suspension(self, obj: Brand) -> dict[str, Any] | None:
        from apps.core.admin_lists import suspension_of

        return suspension_of(obj.owner, self.context)

    def get_campaignsCount(self, obj: Brand) -> int:  # noqa: N802
        count = getattr(obj, "campaign_count", None)
        if count is not None:
            return count
        return obj.campaigns.count()

    def get_postingSpike(self, obj: Brand) -> bool:  # noqa: N802
        from apps.core.admin_lists import posting_spike

        spike = getattr(obj, "has_posting_spike", None)
        if spike is not None:
            return spike
        recent = getattr(obj, "recent_campaign_count", None)
        if recent is None:
            recent = Campaign.objects.filter(brand=obj, created_at__gte=timezone.now() - timedelta(days=30)).count()
        total = self.get_campaignsCount(obj)
        return posting_spike(recent=recent, total=total, created_at=obj.created_at)

    def get_reportsCount(self, obj: Brand) -> int:  # noqa: N802
        count = getattr(obj, "reports_count", None)
        if count is not None:
            return count
        from apps.moderation.models import AbuseReport

        return AbuseReport.objects.filter(target_type="brand", target_id=obj.id).count()


class AdminBrandDetailOutput(AdminBrandListOutput):
    about = serializers.CharField(allow_blank=True)
    location = serializers.CharField(allow_blank=True)
    stateCode = serializers.CharField(source="state_code", allow_blank=True)  # noqa: N815
    contactName = serializers.CharField(source="contact_name", allow_blank=True)  # noqa: N815
    contactRole = serializers.CharField(source="contact_role", allow_blank=True)  # noqa: N815
    instagram = serializers.CharField(allow_blank=True)
    linkedin = serializers.CharField(allow_blank=True)
    twitter = serializers.SerializerMethodField()
    youtube = serializers.SerializerMethodField()
    facebook = serializers.SerializerMethodField()
    socials = serializers.SerializerMethodField()
    socialLinks = serializers.SerializerMethodField()  # noqa: N815
    companyPan = serializers.CharField(source="company_pan", allow_blank=True)  # noqa: N815
    gstinStatus = serializers.CharField(source="gstin_status")  # noqa: N815
    signatoryName = serializers.CharField(source="signatory_name", allow_blank=True)  # noqa: N815
    signatoryDesignation = serializers.CharField(source="signatory_designation", allow_blank=True)  # noqa: N815
    billingAddress = serializers.JSONField(source="billing_address")  # noqa: N815
    billingEmail = serializers.SerializerMethodField()  # noqa: N815
    user = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()
    recentOrders = serializers.SerializerMethodField()  # noqa: N815
    reports = serializers.SerializerMethodField()
    adminHistory = serializers.SerializerMethodField()  # noqa: N815

    class Meta(AdminBrandListOutput.Meta):
        fields = AdminBrandListOutput.Meta.fields + (
            "about",
            "location",
            "stateCode",
            "contactName",
            "contactRole",
            "instagram",
            "linkedin",
            "twitter",
            "youtube",
            "facebook",
            "socials",
            "socialLinks",
            "companyPan",
            "gstinStatus",
            "cin",
            "signatoryName",
            "signatoryDesignation",
            "billingAddress",
            "billingEmail",
            "user",
            "metrics",
            "recentOrders",
            "reports",
            "adminHistory",
        )

    def _extra_socials(self, obj: Brand) -> dict[str, Any]:
        return obj.social_links if isinstance(obj.social_links, dict) else {}

    def get_twitter(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("twitter") or "")

    def get_youtube(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("youtube") or "")

    def get_facebook(self, obj: Brand) -> str:
        return str(self._extra_socials(obj).get("facebook") or "")

    def get_socials(self, obj: Brand) -> dict[str, Any]:
        combined = {k: v for k, v in self._extra_socials(obj).items() if v}
        if obj.instagram:
            combined["instagram"] = obj.instagram
        if obj.linkedin:
            combined["linkedin"] = obj.linkedin
        return combined

    def get_socialLinks(self, obj: Brand) -> dict[str, Any]:  # noqa: N802
        return self.get_socials(obj)

    def get_billingEmail(self, obj: Brand) -> str:  # noqa: N802
        if isinstance(obj.billing_address, dict):
            return obj.billing_address.get("email") or obj.email or getattr(obj.owner, "email", "") or ""
        return obj.email or getattr(obj.owner, "email", "") or ""

    def get_user(self, obj: Brand) -> dict[str, Any] | None:
        return serialize_admin_user_summary(obj.owner)

    def get_metrics(self, obj: Brand) -> dict[str, Any]:
        from apps.orders.models import Order, OrderStatus

        c = count_by(
            Campaign.objects.filter(brand=obj),
            total=None,
            live=Q(moderation_status=ModerationStatus.LIVE),
            pending=Q(moderation_status=ModerationStatus.PENDING_REVIEW),
        )
        o = Order.objects.filter(brand=obj).aggregate(
            total=Count("pk"),
            completed=Count("pk", filter=Q(status=OrderStatus.COMPLETED)),
            spent=Sum("subtotal_paise", filter=Q(status=OrderStatus.COMPLETED)),
        )
        return {
            "totalCampaigns": c["total"],
            "liveCampaigns": c["live"],
            "pendingCampaigns": c["pending"],
            "totalOrders": o["total"],
            "completedOrders": o["completed"],
            "totalSpentPaise": o["spent"] or 0,
        }

    def get_recentOrders(self, obj: Brand) -> list[dict[str, Any]]:  # noqa: N802
        from apps.orders.models import Order

        orders = Order.objects.filter(brand=obj).select_related("creator").order_by("-created_at")[:10]
        return [
            {
                "id": str(o.id),
                "title": o.title,
                "creatorName": o.creator.display_name if o.creator else "",
                "status": o.status,
                "amountPaise": o.subtotal_paise,
                "createdAt": o.created_at,
            }
            for o in orders
        ]

    def get_reports(self, obj: Brand) -> list[dict[str, Any]]:
        from apps.moderation.models import AbuseReport

        reports = AbuseReport.objects.filter(target_type="brand", target_id=obj.id).order_by("-created_at")[:10]
        return [
            {
                "id": str(r.id),
                "reason": r.reason,
                "status": r.status,
                "actionTaken": r.action_taken,
                "createdAt": r.created_at,
            }
            for r in reports
        ]

    def get_adminHistory(self, obj: Brand) -> list[dict[str, Any]]:  # noqa: N802
        from apps.identity.models import AuditLog

        target_ids = [str(obj.id)]
        if obj.owner_id:
            target_ids.append(str(obj.owner_id))
        logs = AuditLog.objects.filter(entity_id__in=target_ids).select_related("actor").order_by("-created_at")[:20]
        return [
            {
                "id": str(log.id),
                "action": log.action,
                "actorEmail": log.actor.email if log.actor else "",
                "detail": log.detail,
                "timestamp": log.created_at,
            }
            for log in logs
        ]
