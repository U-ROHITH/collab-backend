from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction

from apps.brands.models import Brand, BrandHiddenCreator, BrandList, BrandListItem, CartItem
from apps.core.exceptions import Conflict, DomainError, NotFound
from apps.creators.models import Creator, CreatorPackage
from apps.creators.selectors import public_creators
from apps.identity.models import User

_BRAND_FIELDS = {
    "name": "name",
    "about": "about",
    "location": "location",
    "contactName": "contact_name",
    "contactRole": "contact_role",
    "email": "email",
    "website": "website",
    "industry": "industry",
    "legalName": "legal_name",
    "gstin": "gstin",
    "stateCode": "state_code",
    "billingAddress": "billing_address",
    "instagram": "instagram",
    "linkedin": "linkedin",
    "logoUrl": "logo_url",
    "logo": "logo_url",
    "avatarUrl": "logo_url",
    "companyPan": "company_pan",
    "cin": "cin",
    "gstinStatus": "gstin_status",
    "regVerified": "reg_verified",
    "signatoryName": "signatory_name",
    "signatoryDesignation": "signatory_designation",
}


_SENTINEL = object()


def create_brand_for_user(*, user: User, name: str) -> Brand:
    return Brand.objects.create(
        owner=user,
        name=name,
        phone=user.phone or "",
        email=user.email or "",
    )


def update_brand(*, brand: Brand, data: dict[str, Any]) -> Brand:
    data = dict(data)
    phone = data.pop("phone", _SENTINEL)
    if "email" in data and data["email"] is None:
        data["email"] = ""
    for social_key in ("instagram", "linkedin"):
        if social_key in data and data[social_key] is None:
            data[social_key] = ""

    social_links = dict(brand.social_links if isinstance(brand.social_links, dict) else {})
    socials_changed = False
    for map_key in ("socials", "socialLinks"):
        incoming = data.pop(map_key, _SENTINEL)
        if incoming is not _SENTINEL:
            socials_changed = True
            if isinstance(incoming, dict):
                for k, v in incoming.items():
                    cleaned_val = (v or "").strip()
                    if k in ("instagram", "linkedin") and k not in data:
                        data[k] = cleaned_val
                    if cleaned_val:
                        social_links[k] = cleaned_val
                    else:
                        social_links.pop(k, None)
    for extra_key in ("twitter", "youtube", "facebook"):
        if extra_key in data:
            socials_changed = True
            val = (data.pop(extra_key) or "").strip()
            if val:
                social_links[extra_key] = val
            else:
                social_links.pop(extra_key, None)
    for primary_social in ("instagram", "linkedin"):
        if primary_social in data:
            socials_changed = True
            val = (data[primary_social] or "").strip()
            data[primary_social] = val
            if val:
                social_links[primary_social] = val
            else:
                social_links.pop(primary_social, None)
    if socials_changed:
        brand.social_links = social_links

    logo_upload_id = data.pop("logoUploadId", None)
    logo_aliases = [data.pop(k, _SENTINEL) for k in ("logoUrl", "logo", "avatarUrl")]
    resolved_logo = _SENTINEL
    for candidate in logo_aliases:
        if candidate is not _SENTINEL:
            if resolved_logo is _SENTINEL or candidate:
                resolved_logo = candidate

    if logo_upload_id:
        from apps.uploads.models import Upload

        upload = Upload.objects.filter(pk=logo_upload_id, owner=brand.owner).first()
        if upload and upload.public_url:
            resolved_logo = upload.public_url

    if resolved_logo is not _SENTINEL:
        data["logoUrl"] = resolved_logo

    if "category" in data and "industry" not in data:
        data["industry"] = data["category"]

    billing_email = data.pop("billingEmail", None)

    if "billingAddress" in data:
        raw_addr = data.pop("billingAddress")
        if isinstance(raw_addr, str):
            addr = {"raw": raw_addr, "line1": raw_addr}
        elif isinstance(raw_addr, dict):
            addr = dict(raw_addr)
        else:
            addr = {}
        if billing_email:
            addr["email"] = billing_email
        elif "email" not in addr and isinstance(brand.billing_address, dict) and "email" in brand.billing_address:
            addr["email"] = brand.billing_address["email"]
        brand.billing_address = addr
    elif billing_email is not None:
        addr = dict(brand.billing_address if isinstance(brand.billing_address, dict) else {})
        addr["email"] = billing_email
        brand.billing_address = addr

    changes = {_BRAND_FIELDS[k]: v for k, v in data.items() if k in _BRAND_FIELDS}
    for field, value in changes.items():
        setattr(brand, field, value)

    update_fields = list(changes.keys())
    if "billing_address" not in update_fields:
        update_fields.append("billing_address")
    if socials_changed and "social_links" not in update_fields:
        update_fields.append("social_links")
    update_fields.append("updated_at")

    with transaction.atomic():
        if phone is not _SENTINEL:
            from apps.identity.services import update_user_phone

            update_user_phone(user=brand.owner, raw_phone=phone)
            brand.phone = brand.owner.phone or ""
            if "phone" not in update_fields:
                update_fields.append("phone")
        brand.save(update_fields=update_fields)
    from apps.core.public_cache import invalidate

    invalidate()
    return brand


# --- Hidden Creators --------------------------------------------------------------------------
def list_hidden_creator_ids(*, brand: Brand) -> list[str]:
    return [str(cid) for cid in BrandHiddenCreator.objects.filter(brand=brand).values_list("creator_id", flat=True)]


def replace_hidden_creators(*, brand: Brand, creator_ids: list[UUID]) -> list[str]:
    unique_ids: list[UUID] = []
    seen: set[UUID] = set()
    for cid in creator_ids:
        if cid not in seen:
            seen.add(cid)
            unique_ids.append(cid)

    existing = set(Creator.objects.filter(pk__in=unique_ids).values_list("pk", flat=True))
    missing = [str(cid) for cid in unique_ids if cid not in existing]
    if missing:
        raise NotFound(f"Creator not found: {missing[0]}")

    with transaction.atomic():
        BrandHiddenCreator.objects.filter(brand=brand).delete()
        BrandHiddenCreator.objects.bulk_create(
            [BrandHiddenCreator(brand=brand, creator_id=cid) for cid in unique_ids]
        )
    return [str(cid) for cid in unique_ids]


def add_hidden_creator(*, brand: Brand, creator_id: UUID) -> None:
    if not Creator.objects.filter(pk=creator_id).exists():
        raise NotFound("Creator not found.")
    BrandHiddenCreator.objects.get_or_create(brand=brand, creator_id=creator_id)


def remove_hidden_creator(*, brand: Brand, creator_id: UUID) -> None:
    BrandHiddenCreator.objects.filter(brand=brand, creator_id=creator_id).delete()


# --- Lists ------------------------------------------------------------------------------------
def _get_list(brand: Brand, list_id: UUID) -> BrandList:
    obj = BrandList.objects.filter(pk=list_id, brand=brand).first()
    if obj is None:
        raise NotFound()
    return obj


def create_list(*, brand: Brand, name: str) -> BrandList:
    try:
        with transaction.atomic():
            return BrandList.objects.create(brand=brand, name=name)
    except IntegrityError:
        raise Conflict("A list with this name already exists.", code="LIST_NAME_TAKEN") from None


def rename_list(*, brand: Brand, list_id: UUID, name: str) -> BrandList:
    obj = _get_list(brand, list_id)
    obj.name = name
    try:
        with transaction.atomic():
            obj.save(update_fields=["name", "updated_at"])
    except IntegrityError:
        raise Conflict("A list with this name already exists.", code="LIST_NAME_TAKEN") from None
    return obj


def delete_list(*, brand: Brand, list_id: UUID) -> None:
    _get_list(brand, list_id).delete()


def add_creator_to_list(*, brand: Brand, list_id: UUID, creator_id: UUID) -> None:
    obj = _get_list(brand, list_id)
    if not public_creators().filter(pk=creator_id).exists():
        raise NotFound("Creator not found.")
    BrandListItem.objects.get_or_create(list=obj, creator_id=creator_id)


def remove_creator_from_list(*, brand: Brand, list_id: UUID, creator_id: UUID) -> None:
    obj = _get_list(brand, list_id)
    BrandListItem.objects.filter(list=obj, creator_id=creator_id).delete()


# --- Cart -------------------------------------------------------------------------------------
def add_to_cart(*, brand: Brand, package_id: UUID, brief: str) -> CartItem:
    package = CreatorPackage.objects.filter(pk=package_id, active=True, creator__in=public_creators()).first()
    if package is None:
        raise NotFound("Package not found.")
    item, _ = CartItem.objects.update_or_create(brand=brand, package=package, defaults={"brief": brief})
    return item


def remove_from_cart(*, brand: Brand, item_id: UUID) -> None:
    if not CartItem.objects.filter(pk=item_id, brand=brand).delete()[0]:
        raise NotFound()


def checkout_cart(*, brand: Brand, actor: User, usage_rights: dict[str, Any]) -> list[Any]:
    """Create one order per cart item. Prices are read from the package, never from the client."""
    from apps.orders.services import create_order

    with transaction.atomic():
        items = list(CartItem.objects.select_for_update().filter(brand=brand).select_related("package__creator"))
        if not items:
            raise DomainError("Your cart is empty.", code="CART_EMPTY")
        orders = []
        from apps.identity.models import UserStatus

        for item in items:
            package = item.package
            creator_user = getattr(package.creator, "user", None)
            is_active_creator = creator_user is None or creator_user.status == UserStatus.ACTIVE
            if not package.active or not package.creator.is_approved or not is_active_creator:
                raise Conflict(f"'{package.title}' is no longer available.", code="PACKAGE_UNAVAILABLE")
            orders.append(
                create_order(
                    actor=actor,
                    brand=brand,
                    creator=package.creator,
                    source_type="package",
                    source_id=item.pk,
                    title=package.title,
                    deliverables=package.deliverables,
                    brief=item.brief,
                    subtotal_paise=package.price_paise,
                    delivery_days=package.delivery_days,
                    usage_rights=usage_rights,
                )
            )
        CartItem.objects.filter(pk__in=[i.pk for i in items]).delete()
    return orders


def can_view_brand(user: User, brand: Brand) -> bool:
    """Creators see non-suspended brand profiles. Suspended brands return False (404). Brands see their own."""
    from apps.identity.models import Role, UserStatus

    owner = getattr(brand, "owner", None)
    if owner and owner.status == UserStatus.SUSPENDED:
        return False

    if user.role == Role.BRAND:
        return brand.owner_id == user.pk
    creator = getattr(user, "creator", None)
    if creator is not None or user.role == Role.CREATOR:
        return True
    if getattr(user, "is_staff", False) or getattr(user, "role", None) == Role.ADMIN:
        return True
    return False
