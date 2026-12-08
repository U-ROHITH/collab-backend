import hashlib
import json
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import BaseModel


class Role(models.TextChoices):
    BRAND = "brand", "Brand"
    CREATOR = "creator", "Creator"
    ADMIN = "admin", "Admin"


class AdminRole(models.TextChoices):
    SUPER_ADMIN = "super_admin", "Super Admin"
    TRUST_SAFETY = "trust_safety", "Trust & Safety"
    FINANCE = "finance", "Finance"


class UserStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    SUSPENDED = "suspended", "Suspended"
    DEACTIVATED = "deactivated", "Deactivated"


class UserManager(BaseUserManager["User"]):
    use_in_migrations = True

    def create_user(
        self, *, email: str | None = None, phone: str | None = None, password: str | None = None, **extra: object
    ) -> "User":
        if not email and not phone:
            raise ValueError("Email or phone is required.")
        user = self.model(email=self.normalize_email(email) if email else None, phone=phone or None, **extra)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()  # app users log in with OTP only
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str, **extra: object) -> "User":
        extra.setdefault("admin_role", AdminRole.SUPER_ADMIN)
        extra.update(is_staff=True, is_superuser=True, role=Role.ADMIN)
        return self.create_user(email=email, password=password, **extra)


class User(BaseModel, AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True, null=True, blank=True)
    phone = models.CharField(max_length=16, unique=True, null=True, blank=True)  # noqa: DJ001 - NULL keeps unique() usable
    full_name = models.CharField(max_length=120, blank=True)
    role = models.CharField(max_length=16, choices=Role.choices, null=True, blank=True)  # noqa: DJ001 - NULL = not onboarded
    admin_role = models.CharField(  # noqa: DJ001 - NULL = not an admin
        max_length=32, choices=AdminRole.choices, null=True, blank=True, db_index=True
    )
    status = models.CharField(max_length=16, choices=UserStatus.choices, default=UserStatus.ACTIVE)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)
    # Set when an admin creates the account with a password they chose: the owner must replace it first.
    must_change_password = models.BooleanField(default=False, db_default=False)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(email__isnull=False) | Q(phone__isnull=False), name="user_has_email_or_phone"
            ),
            models.CheckConstraint(condition=Q(role__isnull=True) | Q(role__in=Role.values), name="user_role_valid"),
            models.CheckConstraint(
                condition=Q(admin_role__isnull=True) | Q(admin_role__in=AdminRole.values),
                name="user_admin_role_valid",
            ),
            models.CheckConstraint(condition=Q(status__in=UserStatus.values), name="user_status_valid"),
        ]

    @property
    def is_active(self) -> bool:  # type: ignore[override]
        # Checked on every authenticated request: suspended/deactivated users are locked out immediately.
        return self.status == UserStatus.ACTIVE

    def __str__(self) -> str:
        return self.email or self.phone or str(self.id)


class OtpChannel(models.TextChoices):
    SMS = "sms", "SMS"
    EMAIL = "email", "Email"


class OtpPurpose(models.TextChoices):
    LOGIN = "login"
    PASSWORD_RESET = "password_reset"
    SIGNUP = "signup"


class OtpChallenge(BaseModel):
    """One-time code, usable only for the purpose it was requested for. Only an HMAC of the code is stored."""

    channel = models.CharField(max_length=8, choices=OtpChannel.choices)
    destination = models.CharField(max_length=254, db_index=True)  # normalized phone (E.164) or email
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)
    requester_ip = models.GenericIPAddressField(null=True, blank=True)
    # db_default too: other code writing to this table (an unmerged branch shares the database) mustn't break.
    purpose = models.CharField(
        max_length=16, choices=OtpPurpose.choices, default=OtpPurpose.LOGIN, db_default=OtpPurpose.LOGIN
    )

    class Meta:
        indexes = [models.Index(fields=["destination", "created_at"])]


def audit_hash(
    prev_hash: str,
    pk: Any,
    created_at: Any,
    actor_id: Any,
    action: str,
    entity_type: str,
    entity_id: str,
    metadata: Any,
) -> str:
    """SHA-256 link of the audit chain. Must stay byte-for-byte stable: existing rows were hashed with it."""
    payload = (
        f"{prev_hash}:{pk}:{created_at.isoformat() if created_at else ''}:{actor_id or ''}:"
        f"{action}:{entity_type}:{entity_id}:{json.dumps(metadata or {}, sort_keys=True)}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AuditLog(BaseModel):
    """Append-only record of sensitive actions (role grants, admin actions, money)."""

    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=64)
    entity_type = models.CharField(max_length=64)
    entity_id = models.CharField(max_length=64)
    metadata = models.JSONField(default=dict, blank=True)
    hash = models.CharField(max_length=64, blank=True, db_index=True)
    prev_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)

    # Set in Python (not auto_now_add) so the hash, which covers it, is known before the row is written.
    created_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and not self.hash:
            # One INSERT (it used to be INSERT + UPDATE): link to the newest entry, hash, then write.
            if self.created_at is None:
                self.created_at = timezone.now()
            prev = AuditLog.objects.order_by("-created_at", "-id").values_list("hash", flat=True).first()
            self.prev_hash = prev or ""
            self.hash = audit_hash(
                self.prev_hash, self.id, self.created_at, self.actor_id,
                self.action, self.entity_type, self.entity_id, self.metadata,
            )  # fmt: skip
            kwargs.pop("update_fields", None)
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        from apps.core.exceptions import DomainError

        raise DomainError("AuditLog entries are append-only and cannot be deleted.", code="AUDIT_LOG_IMMUTABLE")

    @property
    def admin(self) -> "User | None":
        return self.actor

    @property
    def target(self) -> str:
        return f"{self.entity_type}:{self.entity_id}" if self.entity_type else self.entity_id

    @property
    def detail(self) -> dict[str, Any]:
        return self.metadata

    class Meta:
        indexes = [models.Index(fields=["entity_type", "entity_id"])]


class DeletedIdentity(BaseModel):
    """Keyed hash of an email or phone that belonged to a deleted account, so an admin can't silently re-create it.
    Only the HMAC is kept: the address itself is erased with the account."""

    kind = models.CharField(max_length=8)  # "email" | "phone"
    digest = models.CharField(max_length=64, unique=True)
    user_id = models.UUIDField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.kind}:{self.digest[:8]}"
