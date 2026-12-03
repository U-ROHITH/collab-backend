from typing import Any

from rest_framework import serializers

from apps.core.media import sign_media_url
from apps.core.serializers import StrictSerializer, serialize_admin_user_summary
from apps.creators.models import Category, Creator
from apps.creators.serializers import (
    STAT_KEYS,
    STATS_PLATFORMS,
    RepliesWithinField,
    build_platform_url,
    normalize_handle,
    serialize_portfolio_items,
)
from apps.identity.models import UserStatus
from apps.kyc.admin_serializers import AdminAuditOutput


class AdminCategoryOutput(serializers.ModelSerializer):
    creatorCount = serializers.SerializerMethodField()  # noqa: N815
    isActive = serializers.BooleanField(source="is_active")  # noqa: N815

    class Meta:
        model = Category
        fields = ("id", "name", "slug", "description", "icon", "isActive", "creatorCount")

    def get_creatorCount(self, obj: Category) -> int:  # noqa: N802
        count = getattr(obj, "creator_count", None)
        if count is not None:
            return count
        return Creator.objects.filter(categories__contains=[obj.name]).count()


class AdminCategoryInput(StrictSerializer):
    name = serializers.CharField(min_length=2, max_length=60)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    icon = serializers.CharField(required=False, allow_blank=True, default="")


class AdminCategoryUpdateInput(StrictSerializer):
    name = serializers.CharField(required=False, min_length=2, max_length=60)
    description = serializers.CharField(required=False, allow_blank=True)
    icon = serializers.CharField(required=False, allow_blank=True)
    isActive = serializers.BooleanField(required=False)  # noqa: N815


class AdminCategoryMergeInput(StrictSerializer):
    targetCategoryId = serializers.UUIDField()  # noqa: N815


class AdminCreatorListOutput(serializers.ModelSerializer):
    userId = serializers.UUIDField(source="user_id", read_only=True)  # noqa: N815
    email = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    displayName = serializers.CharField(source="display_name")  # noqa: N815
    avatarUrl = serializers.SerializerMethodField()  # noqa: N815
    primaryPlatform = serializers.CharField(source="primary_platform", allow_null=True)  # noqa: N815
    handle = serializers.SerializerMethodField()
    followers = serializers.SerializerMethodField()
    city = serializers.SerializerMethodField()
    approvalStatus = serializers.CharField(source="approval_status")  # noqa: N815
    featuredOrder = serializers.IntegerField(source="featured_order")  # noqa: N815
    rating = serializers.FloatField(read_only=True)
    status = serializers.SerializerMethodField()
    userStatus = serializers.SerializerMethodField()  # noqa: N815
    suspension = serializers.SerializerMethodField()
    kycStatus = serializers.SerializerMethodField()  # noqa: N815
    upiId = serializers.SerializerMethodField()  # noqa: N815
    reportsCount = serializers.SerializerMethodField()  # noqa: N815
    createdAt = serializers.DateTimeField(source="created_at")  # noqa: N815

    class Meta:
        model = Creator
        fields = (
            "id",
            "userId",
            "email",
            "phone",
            "slug",
            "displayName",
            "avatarUrl",
            "primaryPlatform",
            "handle",
            "followers",
            "city",
            "approvalStatus",
            "badges",
            "featured",
            "featuredOrder",
            "tags",
            "rating",
            "status",
            "userStatus",
            "suspension",
            "kycStatus",
            "upiId",
            "reportsCount",
            "createdAt",
        )

    def get_avatarUrl(self, obj: Creator) -> str | None:  # noqa: N802
        return sign_media_url(obj.avatar_url)

    def get_email(self, obj: Creator) -> str | None:
        return obj.user.email if obj.user else None

    def get_phone(self, obj: Creator) -> str | None:
        return obj.phone or (obj.user.phone if obj.user else None) or None

    def get_city(self, obj: Creator) -> str:
        loc = obj.location or ""
        return loc.split(",")[0].strip() if loc else ""

    def get_handle(self, obj: Creator) -> str:
        links = obj.social_media_links if isinstance(obj.social_media_links, dict) else {}
        order = [p for p in (obj.primary_platform, "instagram", "youtube", "other") if p]
        for platform in order:
            raw = links.get(platform)
            if isinstance(raw, dict):
                raw = raw.get("handle")
            cleaned = normalize_handle(platform, raw)
            if cleaned:
                return cleaned
        return ""

    def get_followers(self, obj: Creator) -> int:
        stats = obj.platform_stats if isinstance(obj.platform_stats, dict) else {}
        total = 0
        has_stat = False
        for entry in stats.values():
            if isinstance(entry, dict) and entry.get("followersCount") is not None:
                total += int(entry["followersCount"])
                has_stat = True
        if has_stat:
            return total
        return int(obj.follower_count or 0)

    def get_status(self, obj: Creator) -> str:
        return obj.user.status if obj.user else "active"

    def get_userStatus(self, obj: Creator) -> str:  # noqa: N802
        return obj.user.status if obj.user else "active"

    def get_suspension(self, obj: Creator) -> dict[str, Any] | None:
        if not obj.user or obj.user.status != UserStatus.SUSPENDED:
            return None
        from apps.identity.models import AuditLog

        audit = (
            AuditLog.objects.filter(entity_id=str(obj.user_id), action="account.suspend")
            .select_related("actor")
            .order_by("-created_at")
            .first()
        )
        if not audit:
            return {"at": None, "by": "system", "reason": "Account suspended"}
        return {
            "at": audit.created_at.isoformat() if audit.created_at else None,
            "by": audit.actor.email or audit.actor.phone if audit.actor else "system",
            "reason": audit.metadata.get("reason", "") if isinstance(audit.metadata, dict) else "",
        }

    def get_kycStatus(self, obj: Creator) -> str:  # noqa: N802
        from apps.kyc.services import status_of

        return status_of(obj.user)

    def get_upiId(self, obj: Creator) -> str | None:  # noqa: N802
        return obj.upi_id or None

    def get_reportsCount(self, obj: Creator) -> int:  # noqa: N802
        count = getattr(obj, "reports_count", None)
        if count is not None:
            return count
        from apps.moderation.models import AbuseReport

        return AbuseReport.objects.filter(target_type="creator", target_id=obj.id).count()


class AdminCreatorDetailOutput(AdminCreatorListOutput):
    region = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()
    languages = serializers.SerializerMethodField()
    portfolio = serializers.SerializerMethodField()
    instagram = serializers.SerializerMethodField()
    youtube = serializers.SerializerMethodField()
    engagementRate = serializers.SerializerMethodField()  # noqa: N815
    packages = serializers.SerializerMethodField()
    gallery = serializers.SerializerMethodField()
    reviewCount = serializers.IntegerField(source="rating_count", read_only=True)  # noqa: N815
    repliesWithin = RepliesWithinField(source="replies_within", allow_null=True)  # noqa: N815
    followerCount = serializers.IntegerField(source="follower_count", allow_null=True)  # noqa: N815
    platformStats = serializers.JSONField(source="platform_stats")  # noqa: N815
    socialMediaLinks = serializers.JSONField(source="social_media_links")  # noqa: N815
    user = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()
    recentOrders = serializers.SerializerMethodField()  # noqa: N815
    reports = serializers.SerializerMethodField()
    adminHistory = serializers.SerializerMethodField()  # noqa: N815

    class Meta(AdminCreatorListOutput.Meta):
        fields = AdminCreatorListOutput.Meta.fields + (
            "bio",
            "categories",
            "location",
            "region",
            "state",
            "languages",
            "dob",
            "gender",
            "portfolio",
            "instagram",
            "youtube",
            "engagementRate",
            "packages",
            "gallery",
            "verified",
            "reviewCount",
            "repliesWithin",
            "followerCount",
            "platformStats",
            "socialMediaLinks",
            "user",
            "metrics",
            "recentOrders",
            "reports",
            "adminHistory",
        )

    def get_region(self, obj: Creator) -> str:
        loc = obj.location or ""
        return loc.split(",", 1)[1].strip() if "," in loc else ""

    def get_state(self, obj: Creator) -> str:
        return self.get_region(obj)

    def get_languages(self, obj: Creator) -> list[str]:
        links = obj.social_media_links if isinstance(obj.social_media_links, dict) else {}
        langs = links.get("languages", [])
        return langs if isinstance(langs, list) else []

    def get_portfolio(self, obj: Creator) -> list[dict[str, str]]:
        return serialize_portfolio_items(obj.portfolio)

    def _platform_detail(self, obj: Creator, platform: str) -> dict[str, Any] | None:
        links = obj.social_media_links if isinstance(obj.social_media_links, dict) else {}
        all_stats = obj.platform_stats if isinstance(obj.platform_stats, dict) else {}
        raw_handle = links.get(platform, "")
        if isinstance(raw_handle, dict):
            raw_handle = raw_handle.get("handle")
        handle = normalize_handle(platform, raw_handle)
        stats = all_stats.get(platform) or {}
        if not isinstance(stats, dict):
            stats = {}
        has_stats = any(stats.get(k) is not None for k in STAT_KEYS)
        if not handle and not has_stats:
            return None
        return {
            "handle": handle,
            "url": build_platform_url(platform, handle),
            "followersCount": stats.get("followersCount"),
            "avgViews": stats.get("avgViews"),
            "engagementRate": stats.get("engagementRate"),
            "verified": bool(obj.verified and stats.get("verified", False)),
        }

    def get_instagram(self, obj: Creator) -> dict[str, Any] | None:
        return self._platform_detail(obj, "instagram")

    def get_youtube(self, obj: Creator) -> dict[str, Any] | None:
        return self._platform_detail(obj, "youtube")

    def get_engagementRate(self, obj: Creator) -> float | None:  # noqa: N802
        stats = obj.platform_stats if isinstance(obj.platform_stats, dict) else {}
        for platform in [p for p in (obj.primary_platform, *STATS_PLATFORMS) if p]:
            entry = stats.get(platform)
            if isinstance(entry, dict) and entry.get("engagementRate") is not None:
                return float(entry["engagementRate"])
        return None

    def get_packages(self, obj: Creator) -> list[dict[str, Any]]:
        return [
            {
                "id": str(p.id),
                "title": p.title,
                "platform": p.platform,
                "deliverables": p.deliverables,
                "price": p.price_paise,
                "deliveryDays": p.delivery_days,
                "active": p.active,
            }
            for p in obj.packages.all()
        ]

    def get_gallery(self, obj: Creator) -> list[dict[str, Any]]:
        items = []
        for m in obj.media.select_related("upload").all():
            upload = getattr(m, "upload", None)
            items.append({
                "id": str(m.id),
                "url": sign_media_url(m.url) or m.url,
                "title": (getattr(upload, "original_filename", "") or "") if upload else "",
            })
        return items

    def get_user(self, obj: Creator) -> dict[str, Any] | None:
        return serialize_admin_user_summary(obj.user)

    def get_metrics(self, obj: Creator) -> dict[str, Any]:
        from apps.orders.models import Dispute, Order, OrderStatus

        orders = list(Order.objects.filter(creator=obj))
        completed = [o for o in orders if o.status == OrderStatus.COMPLETED]
        in_progress = [
            o
            for o in orders
            if o.status
            in (
                OrderStatus.FUNDED,
                OrderStatus.DRAFT_SUBMITTED,
                OrderStatus.REVISION_REQUESTED,
                OrderStatus.APPROVED,
            )
        ]
        disputes = Dispute.objects.filter(order__creator=obj).count()
        gmv_paise = sum(o.subtotal_paise for o in completed)
        return {
            "totalOrders": len(orders),
            "completedOrders": len(completed),
            "inProgressOrders": len(in_progress),
            "disputedOrders": disputes,
            "completionRate": round((len(completed) / len(orders)) * 100, 1) if orders else 100.0,
            "gmvPaise": gmv_paise,
        }

    def get_recentOrders(self, obj: Creator) -> list[dict[str, Any]]:  # noqa: N802
        from apps.orders.models import Order

        orders = Order.objects.filter(creator=obj).select_related("brand").order_by("-created_at")[:10]
        return [
            {
                "id": str(o.id),
                "title": o.title,
                "brandName": o.brand.name if o.brand else "",
                "status": o.status,
                "amountPaise": o.subtotal_paise,
                "createdAt": o.created_at,
            }
            for o in orders
        ]

    def get_reports(self, obj: Creator) -> list[dict[str, Any]]:
        from apps.moderation.models import AbuseReport

        reports = AbuseReport.objects.filter(target_type="creator", target_id=obj.id).order_by("-created_at")[:10]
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

    def get_adminHistory(self, obj: Creator) -> list[dict[str, Any]]:  # noqa: N802
        from apps.identity.models import AuditLog

        target_ids = [str(obj.id)]
        if obj.user_id:
            target_ids.append(str(obj.user_id))
        logs = (
            AuditLog.objects.filter(entity_id__in=target_ids)
            .select_related("actor")
            .order_by("-created_at")[:20]
        )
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


class AdminCreatorCurateInput(StrictSerializer):
    badges = serializers.ListField(child=serializers.CharField(), required=False)
    tags = serializers.ListField(child=serializers.CharField(), required=False)
    featured = serializers.BooleanField(required=False)


class AdminCreatorCurateResult(serializers.Serializer):
    creator = AdminCreatorDetailOutput()
    audit = AdminAuditOutput()


class AdminFeaturedCreatorsOutput(serializers.Serializer):
    featured = AdminCreatorListOutput(many=True)
    eligible = AdminCreatorListOutput(many=True)


class AdminFeaturedOrderInput(StrictSerializer):
    creatorIds = serializers.ListField(child=serializers.UUIDField(), min_length=1)  # noqa: N815
