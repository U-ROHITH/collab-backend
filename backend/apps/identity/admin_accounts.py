"""Admin-created creator and brand accounts: masking, set-password invites, and erased-identity checks."""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.exceptions import Conflict, DomainError
from apps.identity.models import AuditLog, DeletedIdentity, Role, User, UserStatus

logger = logging.getLogger(__name__)

INVITE_SALT = "account-invite"


# --- Masking ----------------------------------------------------------------------------------------


def mask_email(email: str) -> str:
    """'manoj@domain.in' -> 'ma•••@domain.in'. The domain stays so the admin can tell which inbox."""
    local, _, domain = email.partition("@")
    if not domain:
        return "•••"
    return f"{local[:2]}•••@{domain}"


def mask_phone(phone: str) -> str:
    """'+919876543210' -> '+91•••••3210'."""
    digits = phone.lstrip("+")
    prefix = "+91" if phone.startswith("+91") else ""
    return f"{prefix}•••••{digits[-4:]}" if len(digits) >= 4 else "•••"


def mask_destination(value: str | None) -> str | None:
    if not value:
        return None
    return mask_email(value) if "@" in value else mask_phone(value)


# --- Erased identities ------------------------------------------------------------------------------


def _digest(kind: str, value: str) -> str:
    normalized = value.strip().lower()
    return hmac.new(settings.SECRET_KEY.encode(), f"{kind}:{normalized}".encode(), hashlib.sha256).hexdigest()


def remember_deleted_identity(user: User) -> None:
    """Keep a keyed hash of the email and phone of an account being erased (never the values themselves)."""
    rows = [
        DeletedIdentity(kind=kind, digest=_digest(kind, value), user_id=user.pk)
        for kind, value in (("email", user.email), ("phone", user.phone))
        if value
    ]
    if rows:
        DeletedIdentity.objects.bulk_create(rows, ignore_conflicts=True)


def _identity_in_use(email: str, phone: str | None) -> dict[str, list[str]]:
    taken: dict[str, list[str]] = {}
    if (
        User.objects.filter(email__iexact=email).exists()
        or DeletedIdentity.objects.filter(digest=_digest("email", email)).exists()
    ):
        taken["email"] = ["An account with this email already exists or was deleted."]
    if phone and (
        User.objects.filter(phone=phone).exists()
        or DeletedIdentity.objects.filter(digest=_digest("phone", phone)).exists()
    ):
        taken["phone"] = ["An account with this mobile number already exists or was deleted."]
    return taken


# --- Set-password invites ---------------------------------------------------------------------------


def invite_ttl() -> timedelta:
    return timedelta(hours=getattr(settings, "ACCOUNT_INVITE_TTL_HOURS", 72))


def make_invite_token(user: User) -> str:
    """Signed {user, password fingerprint}. Setting a password changes the fingerprint, so a link works once."""
    from apps.identity.services import password_version

    return signing.dumps({"u": str(user.pk), "p": password_version(user)}, salt=INVITE_SALT, compress=True)


def user_for_invite_token(token: str) -> User:
    from apps.identity.services import password_version

    bad = DomainError("This link is invalid or has expired. Ask Linkloom support for a new one.", code="INVITE_INVALID")
    try:
        payload = signing.loads(token, salt=INVITE_SALT, max_age=invite_ttl())
    except signing.BadSignature:
        raise bad from None
    user = User.objects.filter(pk=payload.get("u"), status=UserStatus.ACTIVE).first()
    if user is None or password_version(user) != payload.get("p"):
        raise bad
    return user


def send_invite(user: User) -> datetime:
    from apps.identity.providers import send_email_message

    expires_at = timezone.now() + invite_ttl()
    base = getattr(settings, "ACCOUNT_SET_PASSWORD_URL", "https://linkloom.burntstack.in/set-password")
    link = f"{base}?token={make_invite_token(user)}"
    hours = int(invite_ttl().total_seconds() // 3600)
    text = (
        f"Hi {user.full_name or 'there'},\n\n"
        "A Linkloom account has been created for you. Set your password with this link:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {hours} hours. If you didn't expect this, ignore this email."
    )
    if user.email and not send_email_message(user.email, "Set your Linkloom password", text):
        logger.warning("Account invite email was not delivered for user %s", user.pk)
    return expires_at


def set_password_from_invite(*, token: str, password: str) -> User:
    from apps.identity.services import _set_password_everywhere

    user = user_for_invite_token(token)
    _set_password_everywhere(user, password, action="user.password_set_from_invite")
    User.objects.filter(pk=user.pk).update(must_change_password=False)
    user.must_change_password = False
    return user


# --- Create ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CreatedAccount:
    user: User
    profile_id: str
    invite_expires_at: datetime | None


def admin_create_account(*, admin: User, data: dict[str, Any]) -> CreatedAccount:
    """Create the user and profile the way website sign-up does. KYC and business checks stay not-started."""
    from apps.brands.services import create_brand_for_user
    from apps.creators.services import create_creator_for_user
    from apps.identity.admin_account_profile import audit_copy, save_profile
    from apps.identity.services import record_audit

    email, phone, role = data["email"], data.get("phone"), data["accountType"]
    taken = _identity_in_use(email, phone)
    if taken:
        raise Conflict("This email or mobile number is already used.", code="USER_EXISTS", details=taken)

    send_invite_link = data["sendInvite"]
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                phone=phone,
                password=None if send_invite_link else data["password"],
                full_name=data["fullName"],
                role=role,
                must_change_password=not send_invite_link,
            )
            if role == Role.BRAND:
                profile = create_brand_for_user(user=user, name=data["brandName"])
                profile.contact_name = data["fullName"]
                profile.save(update_fields=["contact_name", "updated_at"])
            else:
                profile = create_creator_for_user(user=user, display_name=data["fullName"])
            if data.get("profile"):
                save_profile(account_type=role, profile=profile, data=data["profile"])
            AuditLog.objects.create(
                actor=user,
                action="signup.completed",
                entity_type="user",
                entity_id=str(user.pk),
                metadata={"role": role, "passwordSet": not send_invite_link, "createdByAdmin": True},
            )
            detail: dict[str, Any] = {
                "userId": str(user.pk),
                "accountType": role,
                "reason": data.get("reason", ""),
                "inviteSent": send_invite_link,
            }
            if data.get("note"):
                detail["note"] = data["note"]
            if "_profileRaw" in data:
                detail["profile"] = audit_copy(data["_profileRaw"])
            record_audit(admin=admin, action="account.create", target=user, detail=detail)
    except IntegrityError:
        raise Conflict("This email or mobile number is already used.", code="USER_EXISTS") from None

    expires_at = send_invite(user) if send_invite_link else None
    return CreatedAccount(user=user, profile_id=str(profile.pk), invite_expires_at=expires_at)
