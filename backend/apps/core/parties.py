"""Public profile cards shown to the other side of a deal (orders, offers, chats, bid lists).

Profile details only. Phone numbers, emails, GSTIN, billing address and payout details are
never included here (contact stays on-platform; see docs/03-security.md).
"""

from typing import Any

from apps.brands.handles import instagram_username
from apps.core.media import sign_media_url
from apps.creators.models import replies_within_label


def creator_public(c: Any) -> dict[str, Any]:
    avatar_url = sign_media_url(c.avatar_url)
    return {
        "id": str(c.id),
        "slug": c.slug,
        "displayName": c.display_name,
        "avatarUrl": avatar_url,
        "avatar_url": avatar_url,
        "avatar": avatar_url,
        "image": avatar_url,
        "bio": c.bio,
        "categories": list(c.categories or []),
        "location": c.location,
        "primaryPlatform": c.primary_platform,
        "repliesWithin": replies_within_label(c.replies_within),
        "verified": c.verified,
        "followerCount": c.followers,
        "rating": c.rating,
        "reviewCount": c.rating_count,
    }


def brand_public(b: Any) -> dict[str, Any]:
    city = (b.billing_address or {}).get("city", "") if isinstance(b.billing_address, dict) else ""
    logo_url = sign_media_url(b.logo_url)
    return {
        "id": str(b.id),
        "name": b.name,
        "logoUrl": logo_url,
        "logo_url": logo_url,
        "avatarUrl": logo_url,
        "avatar_url": logo_url,
        "avatar": logo_url,
        "image": logo_url,
        "industry": b.industry,
        "website": b.website or None,
        "instagram": instagram_username(getattr(b, "instagram", "")),
        "city": city,
        "location": getattr(b, "location", "") or city,
    }
