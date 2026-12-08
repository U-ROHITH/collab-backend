from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel


class Platform(models.TextChoices):
    INSTAGRAM = "instagram", "Instagram"
    YOUTUBE = "youtube", "YouTube"
    OTHER = "other", "Other"


class ApprovalStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class RepliesWithin(models.IntegerChoices):
    """Stored as hours (production's schema); the label is what the API shows and accepts."""

    H1 = 1, "1h"
    H6 = 6, "6h"
    H24 = 24, "24h"
    D3 = 72, "3d"


def replies_within_label(hours: int | None) -> str | None:
    if hours is None:
        return None  # not set by the creator
    return RepliesWithin(hours).label if hours in RepliesWithin.values else f"{hours}h"


class Creator(BaseModel):
    # user is NULL for admin-created catalogue profiles until claimed.
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="creator"
    )
    slug = models.SlugField(max_length=90, unique=True)
    display_name = models.CharField(max_length=80)
    bio = models.TextField(max_length=2000, blank=True)
    categories = ArrayField(models.CharField(max_length=40), default=list, blank=True, size=5)
    location = models.CharField(max_length=80, blank=True)
    # Both stay NULL until the creator picks them: no made-up defaults shown to brands.
    primary_platform = models.CharField(max_length=16, choices=Platform.choices, null=True, blank=True)  # noqa: DJ001 (NULL = not chosen yet)
    replies_within = models.IntegerField(choices=RepliesWithin.choices, null=True, blank=True)
    approval_status = models.CharField(
        max_length=16, choices=ApprovalStatus.choices, default=ApprovalStatus.PENDING, db_index=True
    )
    verified = models.BooleanField(default=False)  # set only from verified social data
    follower_count = models.PositiveIntegerField(null=True, blank=True)  # from social sync, not self-reported
    avatar_url = models.URLField(max_length=500, blank=True)
    dob = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=40, blank=True)
    phone = models.CharField(max_length=16, blank=True, default="")
    portfolio = models.JSONField(default=list, blank=True)
    social_media_links = models.JSONField(default=dict, blank=True)
    social_accounts = models.JSONField(default=list, blank=True)
    # {platform: {followersCount, engagementRate, avgViews}} entered by the creator; handles live in
    # social_media_links. Not verified data: `verified` / `follower_count` stay reserved for social sync.
    platform_stats = models.JSONField(default=dict, blank=True)
    rating_sum = models.PositiveIntegerField(default=0)
    rating_count = models.PositiveIntegerField(default=0)
    badges = models.JSONField(default=list, blank=True)
    featured = models.BooleanField(default=False, db_index=True)
    featured_order = models.PositiveIntegerField(default=0, db_index=True)
    tags = models.JSONField(default=list, blank=True)
    upi_id = models.CharField(max_length=320, blank=True, default="")

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.CheckConstraint(
                condition=Q(approval_status__in=ApprovalStatus.values), name="creator_approval_valid"
            ),
            models.CheckConstraint(
                condition=Q(primary_platform__isnull=True) | Q(primary_platform__in=Platform.values),
                name="creator_platform_valid",
            ),
        ]
        indexes = [models.Index(fields=["approval_status", "created_at"])]

    @property
    def is_approved(self) -> bool:
        return self.approval_status == ApprovalStatus.APPROVED

    def stats_followers(self, primary: str | None = None) -> int | None:
        """Followers from the platform stats: the primary platform's, else any platform's."""
        stats = self.platform_stats if isinstance(self.platform_stats, dict) else {}
        for platform in (primary or self.primary_platform, "instagram", "youtube"):
            entry = stats.get(platform)
            if isinstance(entry, dict) and entry.get("followersCount") is not None:
                return entry["followersCount"]
        return None

    @property
    def followers(self) -> int | None:
        """What cards show: the stats, else the stored count."""
        n = self.stats_followers()
        return n if n is not None else self.follower_count

    @property
    def rating(self) -> float | None:
        return round(self.rating_sum / self.rating_count, 2) if self.rating_count else None

    def __str__(self) -> str:
        return self.display_name


class CreatorPackage(BaseModel):
    creator = models.ForeignKey(Creator, on_delete=models.PROTECT, related_name="packages")
    title = models.CharField(max_length=120)
    description = models.TextField(max_length=2000, blank=True)
    platform = models.CharField(max_length=16, choices=Platform.choices)
    deliverables = models.CharField(max_length=200)
    price_paise = models.BigIntegerField()
    delivery_days = models.PositiveSmallIntegerField()
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ("price_paise", "id")
        constraints = [
            models.CheckConstraint(condition=Q(price_paise__gt=0), name="package_price_positive"),
            models.CheckConstraint(
                condition=Q(delivery_days__gte=1, delivery_days__lte=90), name="package_delivery_days_range"
            ),
        ]
        indexes = [models.Index(fields=["creator", "active"])]

    def __str__(self) -> str:
        return f"{self.creator} — {self.title}"


class CreatorMedia(BaseModel):
    """Portfolio gallery image (public, re-encoded WebP)."""

    creator = models.ForeignKey(Creator, on_delete=models.CASCADE, related_name="media")
    upload = models.OneToOneField("uploads.Upload", on_delete=models.CASCADE, related_name="gallery_item")
    url = models.URLField(max_length=600)
    sort = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("sort", "created_at")


class Category(BaseModel):
    name = models.CharField(max_length=60, unique=True)
    slug = models.SlugField(max_length=80, unique=True)
    description = models.TextField(blank=True, default="")
    icon = models.CharField(max_length=60, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)

    def __str__(self) -> str:
        return self.name

